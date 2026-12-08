/*
Copyright 2017 SAP SE

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

	http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
*/
package controller

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"io"
	"net/http"
	"slices"
	"strings"
	"time"

	"gopkg.in/yaml.v2"

	sentry "github.com/getsentry/sentry-go"
	"github.com/golang/glog"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/errors"
	v1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/util/runtime"
	"k8s.io/apimachinery/pkg/util/wait"
	"k8s.io/client-go/kubernetes"
	"k8s.io/client-go/kubernetes/scheme"
	typedcorev1 "k8s.io/client-go/kubernetes/typed/core/v1"
	"k8s.io/client-go/tools/cache"
	"k8s.io/client-go/tools/record"
	"k8s.io/client-go/util/workqueue"

	apiextensionsclient "k8s.io/apiextensions-apiserver/pkg/client/clientset/clientset"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	apimeta "k8s.io/apimachinery/pkg/api/meta"
	corev1informers "k8s.io/client-go/informers/core/v1"
	corev1listers "k8s.io/client-go/listers/core/v1"

	seederv1 "github.com/sapcc/kubernetes-operators/openstack-seeder/pkg/apis/seeder/v1"
	clientset "github.com/sapcc/kubernetes-operators/openstack-seeder/pkg/client/clientset/versioned"
	seederscheme "github.com/sapcc/kubernetes-operators/openstack-seeder/pkg/client/clientset/versioned/scheme"
	informers "github.com/sapcc/kubernetes-operators/openstack-seeder/pkg/client/informers/externalversions/seeder/v1"
	listers "github.com/sapcc/kubernetes-operators/openstack-seeder/pkg/client/listers/seeder/v1"
)

const controllerAgentName = "openstack-seeder-controller"

const (
	// SuccessSynced is used as part of the Event 'reason' when a OpenstackSeed is synced
	SuccessSynced = "Synced"
	// MessageResourceSynced is the message used for an Event fired when a OpenstackSeed
	// is synced successfully
	MessageResourceSynced = "OpenstackSeed seeded successfully"

	// seedsBySecretIndex is the name of the indexer that maps secret keys to seeds referencing them.
	seedsBySecretIndex = "seedsBySecret"
)

var (
	VERSION = "0.1.0.dev"
)

type Options struct {
	MasterURL        string
	KubeConfig       string
	DryRun           bool
	InterfaceType    string
	ResyncPeriod     time.Duration
	IgnoreNamespaces []string
	OnlyNamespaces   []string
	Threadiness      int
	SeederAddress    string
}

// Controller is the controller implementation for OpenstackSeed resources
type Controller struct {
	Options

	// kubeclientset is a standard kubernetes clientset
	kubeclientset kubernetes.Interface
	// seederclientset is a clientset for our own API group
	seederclientset        clientset.Interface
	apiextensionsclientset apiextensionsclient.Interface

	openstackseedsLister listers.OpenstackSeedLister
	openstackseedsSynced cache.InformerSynced
	openstackSeedIndexer cache.Indexer

	secretsLister corev1listers.SecretLister
	secretsSynced cache.InformerSynced

	// workqueue is a rate limited work queue. This is used to queue work to be
	// processed instead of performing it as soon as a change happens. This
	// means we can ensure we only process a fixed amount of resources at a
	// time, and makes it easy to ensure we are never processing the same item
	// simultaneously in two different workers.
	workqueue workqueue.RateLimitingInterface
	// recorder is an event recorder for recording Event resources to the
	// Kubernetes API.
	recorder record.EventRecorder
}

// NewController returns a new OpenstackSeed controller
func NewController(
	options Options,
	kubeclientset kubernetes.Interface,
	apiextensionsclientset apiextensionsclient.Interface,
	seederclientset clientset.Interface,
	openstackseedInformer informers.OpenstackSeedInformer,
	secretInformer corev1informers.SecretInformer) *Controller {
	glog.Infof("Creating new OpenstackSeederController in version %v", VERSION)

	// initialize custom resource using a CustomResourceDefinition if it does not exist
	_, err := CreateCustomResourceDefinition(apiextensionsclientset)
	if err != nil && !apierrors.IsAlreadyExists(err) {
		glog.Fatalf("Couldn't create OpenstackSeed CRD: %v", err)
	}

	// Create event broadcaster
	// Add openstackseed-controller types to the default Kubernetes Scheme so Events can be
	// logged for openstackseed-controller types.
	seederscheme.AddToScheme(scheme.Scheme)
	glog.Info("Creating event broadcaster")
	eventBroadcaster := record.NewBroadcaster()
	eventBroadcaster.StartLogging(glog.Infof)
	eventBroadcaster.StartRecordingToSink(&typedcorev1.EventSinkImpl{Interface: kubeclientset.CoreV1().Events("")})
	recorder := eventBroadcaster.NewRecorder(scheme.Scheme, corev1.EventSource{Component: controllerAgentName})

	// Register an indexer on the seed informer keyed by referenced secret (namespace/name).
	// This allows O(1) reverse lookup: given a Secret, find all seeds that reference it.
	if err := openstackseedInformer.Informer().AddIndexers(cache.Indexers{
		seedsBySecretIndex: func(obj interface{}) ([]string, error) {
			seed, ok := obj.(*seederv1.OpenstackSeed)
			if !ok {
				return nil, nil
			}
			ns := seed.ObjectMeta.Namespace
			var keys []string
			for _, domain := range seed.Spec.Domains {
				for _, user := range domain.Users {
					if user.PasswordFrom != nil {
						secretNS := user.PasswordFrom.Namespace
						if secretNS == "" {
							secretNS = ns
						}
						keys = append(keys, secretNS+"/"+user.PasswordFrom.Name)
					}
				}
			}
			return keys, nil
		},
	}); err != nil {
		glog.Fatalf("Failed to add seed indexer: %v", err)
	}

	controller := &Controller{
		Options:                options,
		kubeclientset:          kubeclientset,
		seederclientset:        seederclientset,
		apiextensionsclientset: apiextensionsclientset,
		openstackseedsLister:   openstackseedInformer.Lister(),
		openstackseedsSynced:   openstackseedInformer.Informer().HasSynced,
		openstackSeedIndexer:   openstackseedInformer.Informer().GetIndexer(),
		secretsLister:          secretInformer.Lister(),
		secretsSynced:          secretInformer.Informer().HasSynced,
		workqueue:              workqueue.NewNamedRateLimitingQueue(workqueue.DefaultControllerRateLimiter(), "OpenstackSeeds"),
		recorder:               recorder,
	}

	glog.Info("Setting up event handlers")
	// Set up an event handler for when OpenstackSeed resources change
	openstackseedInformer.Informer().AddEventHandler(cache.ResourceEventHandlerFuncs{
		AddFunc: controller.enqueueOpenstackSeed,
		UpdateFunc: func(old, new interface{}) {
			controller.enqueueOpenstackSeed(new)
		},
	})
	// Watch Secrets so that a password change re-triggers the seeds that reference it.
	secretInformer.Informer().AddEventHandler(cache.ResourceEventHandlerFuncs{
		UpdateFunc: func(old, new interface{}) {
			controller.handleSecretChange(new)
		},
		DeleteFunc: controller.handleSecretChange,
	})
	return controller
}

// Run will set up the event handlers for types we are interested in, as well
// as syncing informer caches and starting workers. It will block until stopCh
// is closed, at which point it will shutdown the workqueue and wait for
// workers to finish processing their current work items.
func (c *Controller) Run(threadiness int, stopCh <-chan struct{}) error {
	defer runtime.HandleCrash()
	defer c.workqueue.ShutDown()

	// Start the informer factories to begin populating the informer caches
	glog.Info("Starting OpenstackSeed controller")

	// Wait for the caches to be synced before starting workers
	glog.Info("Waiting for informer caches to sync")
	if ok := cache.WaitForCacheSync(stopCh, c.openstackseedsSynced, c.secretsSynced); !ok {
		return fmt.Errorf("failed to wait for caches to sync")
	}

	glog.Info("Starting workers")
	// Launch two workers to process OpenstackSeed resources
	for i := 0; i < threadiness; i++ {
		go wait.Until(c.runWorker, time.Second, stopCh)
	}

	glog.Info("Started workers")
	<-stopCh
	glog.Info("Shutting down workers")

	return nil
}

// runWorker is a long-running function that will continually call the
// processNextWorkItem function in order to read and process a message on the
// workqueue.
func (c *Controller) runWorker() {
	for c.processNextWorkItem() {
	}
}

// processNextWorkItem will read a single work item off the workqueue and
// attempt to process it, by calling the seedHandler.
func (c *Controller) processNextWorkItem() bool {
	obj, shutdown := c.workqueue.Get()

	if shutdown {
		return false
	}

	// We wrap this block in a func so we can defer c.workqueue.Done.
	err := func(obj interface{}) error {
		// We call Done here so the workqueue knows we have finished
		// processing this item. We also must remember to call Forget if we
		// do not want this work item being re-queued. For example, we do
		// not call Forget if a transient error occurs, instead the item is
		// put back on the workqueue and attempted again after a back-off
		// period.
		defer c.workqueue.Done(obj)
		var key string
		var ok bool
		// We expect strings to come off the workqueue. These are of the
		// form namespace/name. We do this as the delayed nature of the
		// workqueue means the items in the informer cache may actually be
		// more up to date that when the item was initially put onto the
		// workqueue.
		if key, ok = obj.(string); !ok {
			// As the item in the workqueue is actually invalid, we call
			// Forget here else we'd go into a loop of attempting to
			// process a work item that is invalid.
			c.workqueue.Forget(obj)
			runtime.HandleError(fmt.Errorf("expected string in workqueue but got %#v", obj))
			return nil
		}
		// Run the seedHandler, passing it the namespace/name string of the
		// OpenstackSeed resource to be synced.
		if err := c.seedHandler(key); err != nil {
			// drop from queue, since it has an issue and can't be processed
			c.workqueue.Forget(obj)
			return fmt.Errorf("error syncing '%s': %s", key, err.Error())
		}
		// Finally, if no error occurs we Forget this item so it does not
		// get queued again until another change happens.
		c.workqueue.Forget(obj)
		glog.V(2).Infof("Successfully synced '%s'", key)
		return nil
	}(obj)

	if err != nil {
		runtime.HandleError(err)
		return true
	}

	return true
}

// seedHandler compares the actual state with the desired, and attempts to
// converge the two. It then updates the Status block of the OpenstackSeed resource
// with the current status of the resource.
func (c *Controller) seedHandler(key string) error {

	glog.V(2).Infof("Processing %s ..", key)

	// Convert the namespace/name string into a distinct namespace and name
	namespace, name, err := cache.SplitMetaNamespaceKey(key)
	if err != nil {
		runtime.HandleError(fmt.Errorf("invalid resource key: %s", key))
		return nil
	}

	// Get the OpenstackSeed resource with this namespace/name
	seed, err := c.openstackseedsLister.OpenstackSeeds(namespace).Get(name)
	if err != nil {
		// The OpenstackSeed resource may no longer exist, in which case we stop
		// processing.
		if errors.IsNotFound(err) {
			runtime.HandleError(fmt.Errorf("seed '%s' in work queue no longer exists", key))
			return nil
		}

		return err
	}

	// to allow to ignore seeds from a particular namespace
	if slices.Contains(c.Options.IgnoreNamespaces, seed.ObjectMeta.Namespace) {
		glog.Infof("Ignoring seeds from %s Namespace.", seed.ObjectMeta.Namespace)
		return nil
	}

	// to only apply seeds from a particular namespace and ignore the rest
	if len(c.Options.OnlyNamespaces) > 0 {
		if !slices.Contains(c.Options.OnlyNamespaces, seed.ObjectMeta.Namespace) {
			glog.Infof("Ignoring seeds from %s Namespace. Only seeds from %v Namespaces will be applied.", seed.ObjectMeta.Namespace, c.Options.OnlyNamespaces)
			return nil
		}
	}

	// Cheap pre-check: hash this seed's own raw spec + each direct dependency's
	// ResourceVersion (from the lister cache, no API calls). If nothing changed,
	// skip the expensive dependency merge and YAML serialization entirely.
	inputHash, err := c.computeInputHash(seed)
	if err != nil {
		hashErr := fmt.Errorf("failed to compute input hash for '%s/%s': %w", seed.ObjectMeta.Namespace, seed.ObjectMeta.Name, err)
		c.updateFailedStatus(seed, "", hashErr)
		return hashErr
	}
	if seed.Status.SpecHash == inputHash {
		glog.V(2).Infof("Seed %s/%s inputs unchanged (hash %s), skipping", seed.ObjectMeta.Namespace, seed.ObjectMeta.Name, inputHash)
		return nil
	}

	result := &seederv1.OpenstackSeed{ObjectMeta: seed.ObjectMeta, Status: seed.Status}

	err = c.resolveSeedDependencies(result, seed)
	if err != nil {
		msg := fmt.Errorf("failed to process openstackseed '%s/%s': %s", seed.ObjectMeta.Namespace, seed.ObjectMeta.Name, err.Error())
		sentry.CaptureException(msg)
		glog.Errorf("ERROR: %s", msg.Error())
		c.updateFailedStatus(seed, inputHash, msg)
		return msg
	}

	if err = c.resolveUserPasswords(result, seed); err != nil {
		pwErr := fmt.Errorf("failed to resolve passwords for '%s/%s': %w", seed.ObjectMeta.Namespace, seed.ObjectMeta.Name, err)
		c.updateFailedStatus(seed, inputHash, pwErr)
		return pwErr
	}

	yamlSeed, err := yaml.Marshal(result.Spec)
	if err != nil {
		glog.Errorf("ERROR: parsing  yaml file: %s .", err.Error())
		c.updateFailedStatus(seed, inputHash, err)
		return err
	}

	glog.Infof("Seeding %s/%s ..", seed.ObjectMeta.Namespace, seed.ObjectMeta.Name)

	addr := c.Options.SeederAddress
	if addr == "" {
		addr = "http://127.0.0.1:8080"
	}

	if err = c.callSidecar(addr, yamlSeed); err != nil {
		msg := fmt.Errorf("failed to seed '%s/%s' - version %s: %w", seed.ObjectMeta.Namespace, seed.ObjectMeta.Name, seed.ObjectMeta.ResourceVersion, err)
		sentry.CaptureException(msg)
		glog.Errorf("ERROR: %s", msg.Error())
		c.updateFailedStatus(seed, inputHash, msg)
		return msg
	}

	glog.Infof("Seeding of %s/%s - version %s done.", seed.ObjectMeta.Namespace, seed.ObjectMeta.Name, seed.ObjectMeta.ResourceVersion)

	// Update the status of the OpenstackSeed resource to reflect the current state of the seed instance.
	// A failure here is non-fatal: the seed was applied successfully. The next reconcile will re-seed
	// (hash won't match) and retry the status write.
	if err = c.updateOpenstackSeedStatus(seed, time.Now(), inputHash, v1.ConditionTrue, "Synced", ""); err != nil {
		glog.Warningf("WARNING: could not update status for %s/%s: %v", seed.ObjectMeta.Namespace, seed.ObjectMeta.Name, err)
	}

	c.recorder.Event(seed, corev1.EventTypeNormal, SuccessSynced, MessageResourceSynced)
	return nil
}

// computeInputHash returns a hash of this seed's own raw spec, the
// ResourceVersion of each direct dependency (read from the lister cache,
// no API calls), and the ResourceVersion of each Secret referenced via
// passwordFrom. It changes if and only if the seed itself, one of its
// direct dependencies, or a referenced Secret was updated, allowing
// seedHandler to skip the expensive resolveSeedDependencies + yaml.Marshal
// when nothing changed.
//
// Transitive propagation happens naturally: if dep C changes, its controller
// re-seeds C and bumps C's ResourceVersion, which then changes the hash of
// any seed B that lists C as a dependency, triggering B's reconcile, which
// bumps B's ResourceVersion, and so on up the chain.
func (c *Controller) computeInputHash(seed *seederv1.OpenstackSeed) (string, error) {
	h := sha256.New()

	raw, err := yaml.Marshal(seed.Spec)
	if err != nil {
		return "", err
	}
	h.Write(raw)

	for _, depKey := range seed.Spec.Dependencies {
		namespace, name, err := cache.SplitMetaNamespaceKey(depKey)
		if err != nil {
			return "", err
		}
		if namespace == "" {
			namespace = seed.ObjectMeta.Namespace
		}
		dep, err := c.openstackseedsLister.OpenstackSeeds(namespace).Get(name)
		if err != nil {
			return "", fmt.Errorf("dependency '%s/%s' not found: %w", namespace, name, err)
		}
		h.Write([]byte(dep.ResourceVersion))
	}

	for _, domain := range seed.Spec.Domains {
		for _, user := range domain.Users {
			if user.PasswordFrom == nil || (user.Deleted != nil && *user.Deleted) {
				continue
			}
			ns := user.PasswordFrom.Namespace
			if ns == "" {
				ns = seed.ObjectMeta.Namespace
			}
			secret, err := c.secretsLister.Secrets(ns).Get(user.PasswordFrom.Name)
			if err != nil {
				return "", fmt.Errorf("secret '%s/%s' for user '%s' not found: %w", ns, user.PasswordFrom.Name, user.Name, err)
			}
			h.Write([]byte(secret.ResourceVersion))
		}
	}

	return hex.EncodeToString(h.Sum(nil)), nil
}

func (c *Controller) callSidecar(addr string, yamlData []byte) error {
	const maxAttempts = 10
	const retryDelay = 3 * time.Second

	var lastErr error
	for i := 0; i < maxAttempts; i++ {
		resp, err := http.Post(addr+"/seed", "application/x-yaml", bytes.NewReader(yamlData))
		if err != nil {
			if i == 0 {
				glog.Infof("sidecar not ready yet, will retry: %v", err)
			}
			lastErr = err
			time.Sleep(retryDelay)
			continue
		}
		defer resp.Body.Close()
		body, _ := io.ReadAll(resp.Body)
		if resp.StatusCode != http.StatusOK {
			return fmt.Errorf("sidecar returned %d: %s", resp.StatusCode, strings.TrimSpace(string(body)))
		}
		return nil
	}
	return fmt.Errorf("sidecar not reachable after %d attempts: %w", maxAttempts, lastErr)
}

func (c *Controller) resolveUserPasswords(result *seederv1.OpenstackSeed, seed *seederv1.OpenstackSeed) error {
	defaultNamespace := seed.ObjectMeta.Namespace
	for di := range result.Spec.Domains {
		for ui := range result.Spec.Domains[di].Users {
			user := &result.Spec.Domains[di].Users[ui]
			if user.PasswordFrom == nil || (user.Deleted != nil && *user.Deleted) {
				continue
			}
			ns := user.PasswordFrom.Namespace
			if ns == "" {
				ns = defaultNamespace
			}
			secret, err := c.kubeclientset.CoreV1().Secrets(ns).Get(context.TODO(), user.PasswordFrom.Name, v1.GetOptions{})
			if err != nil {
				return fmt.Errorf("secret '%s/%s' for user '%s': %w", ns, user.PasswordFrom.Name, user.Name, err)
			}
			val, ok := secret.Data[user.PasswordFrom.Key]
			if !ok {
				return fmt.Errorf("secret '%s/%s' has no key '%s' (user '%s')", ns, user.PasswordFrom.Name, user.PasswordFrom.Key, user.Name)
			}
			user.Password = string(val)
			user.PasswordFrom = nil
		}
	}
	return nil
}

func (c *Controller) updateOpenstackSeedStatus(seed *seederv1.OpenstackSeed, lastSeeded time.Time, specHash string, condStatus v1.ConditionStatus, reason, message string) error {
	// NEVER modify objects from the store. It's a read-only, local cache.
	// You can use DeepCopy() to make a deep copy of original object and modify this copy
	// Or create a copy manually for better performance
	seedCopy := seed.DeepCopy()
	seedCopy.Status.Processed = lastSeeded.Format(time.RFC3339)
	// Only persist the hash on success so a failed reconcile retries next time.
	if condStatus == v1.ConditionTrue {
		seedCopy.Status.SpecHash = specHash
	}
	apimeta.SetStatusCondition(&seedCopy.Status.Conditions, v1.Condition{
		Type:               "Ready",
		Status:             condStatus,
		Reason:             reason,
		Message:            message,
		LastTransitionTime: v1.Now(),
	})
	// UpdateStatus only updates the Status block; it won't allow changes to Spec.
	_, err := c.seederclientset.OpenstackV1().OpenstackSeeds(seed.Namespace).UpdateStatus(context.TODO(), seedCopy, v1.UpdateOptions{})
	return err
}

func (c *Controller) updateFailedStatus(seed *seederv1.OpenstackSeed, inputHash string, err error) {
	if uerr := c.updateOpenstackSeedStatus(seed, time.Now(), inputHash, v1.ConditionFalse, "Failed", err.Error()); uerr != nil {
		glog.Warningf("WARNING: could not update failed status for %s/%s: %v", seed.ObjectMeta.Namespace, seed.ObjectMeta.Name, uerr)
	}
}

// handleSecretChange is called when a Secret is updated or deleted. It looks up
// all seeds that reference the secret via passwordFrom using the indexer, and
// re-enqueues them so their passwords are re-resolved.
func (c *Controller) handleSecretChange(obj interface{}) {
	var secret *corev1.Secret
	switch v := obj.(type) {
	case *corev1.Secret:
		secret = v
	case cache.DeletedFinalStateUnknown:
		var ok bool
		secret, ok = v.Obj.(*corev1.Secret)
		if !ok {
			return
		}
	default:
		return
	}
	key := secret.Namespace + "/" + secret.Name
	seeds, err := c.openstackSeedIndexer.ByIndex(seedsBySecretIndex, key)
	if err != nil {
		runtime.HandleError(fmt.Errorf("error listing seeds for secret %s: %v", key, err))
		return
	}
	for _, obj := range seeds {
		glog.V(2).Infof("Secret %s changed, re-enqueuing seed %s", key, obj.(*seederv1.OpenstackSeed).Name)
		c.enqueueOpenstackSeed(obj)
	}
}

// enqueueOpenstackSeed takes a OpenstackSeed resource and converts it into a namespace/name
// string which is then put onto the work queue. This method should *not* be
// passed resources of any type other than OpenstackSeed.
func (c *Controller) enqueueOpenstackSeed(obj interface{}) {
	var key string
	var err error
	if key, err = cache.MetaNamespaceKeyFunc(obj); err != nil {
		runtime.HandleError(err)
		return
	}
	c.workqueue.AddRateLimited(key)
}

func (c *Controller) resolveSeedDependencies(result *seederv1.OpenstackSeed, seed *seederv1.OpenstackSeed) (err error) {
	if result.Status.VisitedDependencies == nil {
		result.Status.VisitedDependencies = make(map[string]bool)
	}

	var name = seed.ObjectMeta.Namespace + "/" + seed.ObjectMeta.Name

	if result.Status.VisitedDependencies[name] {
		// visited already, skip now
		return nil
	}

	if len(seed.Spec.Dependencies) > 0 {
		for _, v := range seed.Spec.Dependencies {
			var spec *seederv1.OpenstackSeed

			// Convert the namespace/name string into a distinct namespace and name
			namespace, name, err := cache.SplitMetaNamespaceKey(v)
			if namespace == "" {
				namespace = seed.ObjectMeta.Namespace
			}
			if slices.Contains(c.Options.IgnoreNamespaces, namespace) {
				return fmt.Errorf("refusing to resolve dependency '%s/%s' because its namespace is out of scope for this seeder", namespace, name)
			}
			if len(c.Options.OnlyNamespaces) > 0 {
				if !slices.Contains(c.Options.OnlyNamespaces, namespace) {
					return fmt.Errorf("refusing to resolve dependency '%s/%s' because its namespace is not in scope for this seeder", namespace, name)
				}
			}

			spec, err = c.openstackseedsLister.OpenstackSeeds(namespace).Get(name)
			if err != nil {
				msg := fmt.Errorf("dependency '%s/%s' of '%s/%s' not found", namespace, name, seed.ObjectMeta.Namespace, seed.ObjectMeta.Name)
				sentry.CaptureException(msg)
				glog.Errorf("ERROR: %s", msg.Error())
				return err
			}
			glog.Infof("Processing dependency '%s' of '%s'.", v, name)
			err = c.resolveSeedDependencies(result, spec)
			if err != nil {
				return err
			}
		}
	}
	result.Status.VisitedDependencies[name] = true
	err = result.Spec.MergeSpec(seed.Spec)
	return err
}
