import logging
from collections import defaultdict
from functools import lru_cache

from novaclient import client as novaclient
from novaclient import exceptions as novaexceptions
from osc_placement.http import SessionClient as placementclient
from osc_placement.resources.resource_class import PER_CLASS_URL

from openstack_seeder.utils import sanitize


def seed_project_flavors(project, flavors, args, sess):
    """
    seed a projects compute flavors
    """

    logging.debug("seeding flavors of project %s" % project.name)

    # grab a nova client
    nova = novaclient.Client("2.1", session=sess,
                             endpoint_type=args.interface + 'URL')
    for flavorid in flavors:
        try:
            # validate flavor-id
            nova.flavors.get(flavorid)
            # check if project has access
            access = set([a.tenant_id for a in
                          nova.flavor_access.list(flavor=flavorid)])
            if project.id not in access:
                # add it
                logging.info(
                    "adding flavor '%s' access to project '%s" % (flavorid, project.name))
                nova.flavor_access.add_tenant_access(flavorid, project.id)
        except Exception as e:
            logging.error(
                "could not add flavor-id '%s' access for project '%s': %s" % (
                    flavorid, project.name, e))
            raise


def seed_resource_class(resource_class, args, sess):
    logging.debug("seeding resource-class %s" % resource_class)

    try:
        ks_filter = {
            'service_type': 'placement',
            'interface': args.interface,
        }

        # api_version=1.7 -> idempotent resource class creation
        http = placementclient(
            session=sess, ks_filter=ks_filter, api_version='1.7')
        result = http.request('PUT', PER_CLASS_URL.format(name=resource_class))
    except Exception as e:
        logging.error("Failed to seed resource-class %s: %s" %
                      (resource_class, e))


def seed_trait(trait, args, sess):
    try:
        ks_filter = {'service_type': 'placement', 'interface': args.interface}
        http = placementclient(
            session=sess, ks_filter=ks_filter, api_version='1.6')
        http.request('PUT', '/traits/{}'.format(trait))
    except Exception as e:
        logging.error("Failed to seed trait %s: %s" % (trait, e))


def _get_available_traits(sess, args):
    """Return the list of all traits already created in this openstack region."""
    try:
        ks_filter = {'service_type': 'placement', 'interface': args.interface}
        http = placementclient(
            session=sess, ks_filter=ks_filter, api_version='1.6')
        result = http.request('GET', '/traits')
    except Exception as e:
        logging.error(
            "Failed checking for trait resource providers: {}".format(e))
        return set()
    return set(result.json().get("traits", []))


@lru_cache
def _rps_exist_with_all_required_traits(sess, keystone_interface_type, traits) -> bool:
    """Check for resource providers with all of the given traits"""
    try:
        ks_filter = {'service_type': 'placement', 'interface': keystone_interface_type}
        http = placementclient(session=sess, ks_filter=ks_filter, api_version='1.18')
        result = http.request('GET', f'/resource_providers?required={",".join(traits)}')
    except Exception as e:
        logging.error(
            "Failed checking for resource providers with traits: {}".format(e))
        return False
    return bool(result.json().get("resource_providers"))


def check_seedable_flavors_and_resourceclasses_and_traits(flavors, sess, args):
    """Sanitize flavors and check for missing/faulty specs, missing id/name,
    and missing trait providers in the region.

    Returns a tuple of:
        * a list of all seedable flavors
        * a list of resource classes required by the flavors
        * a list of traits mentioned by the flavors
    """
    required_resource_classes = set()
    mentioned_traits = set()
    sanitized_flavors = []
    for flavor in flavors:
        flavor = sanitize(flavor, (
            'id', 'name', 'ram', 'disk', 'vcpus', 'swap', 'rxtx_factor',
            'is_public', 'disabled', 'ephemeral', 'extra_specs'))
        if 'name' not in flavor or not flavor['name']:
            logging.warn(
                "skipping flavor '{}', since it has no name".format(flavor))
            continue
        if 'id' not in flavor or not flavor['id']:
            logging.warn(
                "skipping flavor '{}', since its id is missing".format(flavor))
            continue
        required_traits = set()
        if 'extra_specs' in flavor:
            extra_specs = flavor['extra_specs']
            if not isinstance(extra_specs, dict):
                logging.warn("skipping flavor '{}', since it has invalid extra_specs"
                             .format(flavor))
                continue

            for k, v in extra_specs.items():
                if k.startswith('resources:CUSTOM_'):
                    resource_class = k.split(':', 1)[-1]
                    required_resource_classes.add(resource_class)
                if k.startswith('trait:CUSTOM_'):
                    trait = k.split(':', 1)[-1]
                    mentioned_traits.add(trait)
                    if v == "required":
                        required_traits.add(trait)

        sanitized_flavors.append((flavor, required_traits))

    seedable_flavors = []
    unseedable_flavorids_by_traits = defaultdict(set)
    for flavor, required_traits in sanitized_flavors:
        if not required_traits:
            seedable_flavors.append(flavor)
            continue

        if _rps_exist_with_all_required_traits(sess, args.interface,
                                               frozenset(required_traits)):
            seedable_flavors.append(flavor)
            continue
        unseedable_flavorids_by_traits[", ".join(required_traits)].add(flavor['id'])

    if unseedable_flavorids_by_traits:
        for traits_str, flavorids in unseedable_flavorids_by_traits.items():
            logging.warn("Flavors {} need a resource provider with traits '{}' and will"
                         " not be seeded".format(', '.join(flavorids), traits_str))
        logging.warn("You can add missing traits to resource providers with\n"
                     "    'openstack resource provider trait set --trait <TRAIT>"
                     " <RP-UUID>'\n"
                     "and then wait for the seeder to run again.")

    missing_traits = list(mentioned_traits - _get_available_traits(sess, args))
    if missing_traits:
        logging.info(
            "Found traits mentioned in flavors missing in Nova: {}".format(missing_traits))

    logging.info("Found resource classes: {}".format(
        list(required_resource_classes)))
    return seedable_flavors, required_resource_classes, missing_traits


def seed_flavor(flavor, args, sess):
    logging.debug("seeding flavor %s" % flavor)

    try:
        nova = novaclient.Client("2.1", session=sess,
                                 endpoint_type=args.interface + 'URL')

        # we need to pop the extra_specs, because Nova handles them at their
        # own endpoint and does not understand us posting them with the rest of
        # the flavor
        extra_specs = flavor.pop('extra_specs', None)

        # wtf, flavors has no update(): needs to be dropped and re-created instead
        create = False
        resource = None
        try:
            resource = nova.flavors.get(flavor['id'])

            # 'rename' some attributes, since api and internal representation differ
            flavor_cmp = flavor.copy()
            if 'is_public' in flavor_cmp:
                flavor_cmp['os-flavor-access:is_public'] = flavor_cmp.pop(
                    'is_public')
            if 'disabled' in flavor_cmp:
                flavor_cmp['OS-FLV-DISABLED:disabled'] = flavor_cmp.pop(
                    'disabled')
            if 'ephemeral' in flavor_cmp:
                flavor_cmp['OS-FLV-EXT-DATA:ephemeral'] = flavor_cmp.pop(
                    'ephemeral')

            # check for delta
            for attr in list(flavor_cmp.keys()):
                if flavor_cmp[attr] != getattr(resource, attr):
                    logging.info(
                        "deleting flavor '%s' to re-create, since '%s' differs" %
                        (flavor['name'], attr))
                    resource.delete()
                    create = True
                    break
        except novaexceptions.NotFound:
            create = True

        # (re-) create the flavor
        if create:
            logging.info("creating flavor '%s'" % flavor['name'])
            flavor['flavorid'] = flavor.pop('id')
            resource = nova.flavors.create(**flavor)

        # take care of the flavors extra specs
        if extra_specs and resource:
            set_extra_specs = False
            try:
                keys = resource.get_keys()
                for k, v in extra_specs.items():
                    if v != keys.get(k, ''):
                        keys[k] = v
                        set_extra_specs = True
            except novaexceptions.NotFound:
                set_extra_specs = True
                keys = extra_specs

            if set_extra_specs:
                logging.info(
                    "updating extra-specs '%s' of flavor '%s'" % (
                        keys, flavor['name']))
                resource.set_keys(keys)
    except Exception as e:
        logging.error("Failed to seed flavor %s: %s" % (flavor, e))
        raise
