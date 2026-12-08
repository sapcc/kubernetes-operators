import logging

from keystoneclient.v3 import client as keystoneclient

import openstack_seeder.utils as _state
from openstack_seeder.keystone import (
    seed_role, seed_role_inference, seed_region, seed_service, seed_domain,
    resolve_group_members, resolve_role_assignments,
)
from openstack_seeder.neutron import seed_rbac_policy
from openstack_seeder.nova import (
    seed_flavor, seed_resource_class, seed_trait, _get_available_traits,
    check_seedable_flavors_and_resourceclasses_and_traits,
)
from openstack_seeder.cinder import seed_volume_type, seed_share_type


def seed_quota_class_sets(quota_class_set, sess):
    # this have been patched into Nova to create custom quotas (flavor based)
    for quota_class, quotas in quota_class_set.items():
        logging.debug("seeding nova quota-class-set %s" % quota_class)

        try:
            resp = sess.post('/os-quota-class-sets/' + quota_class,
                             endpoint_filter={'service_type': 'compute',
                                              'interface': 'public'},
                             json=dict({"quota_class_set": quotas}))
            logging.debug("Create/Update os-quota-class-set : %s" % resp.text)
        except Exception as e:
            logging.error("could not seed quota-class-set %s: %s" %
                          (quota_class, e))
            raise


def _seed(resource_type, name, fn, *args, **kwargs):
    try:
        fn(*args, **kwargs)
    except Exception as e:
        raise Exception("failed to seed %s '%s': %s" % (resource_type, name, e)) from e


def seed_config(config, args, sess):
    _state.group_members = {}
    _state.role_assignments = []
    flavors: list = []
    resource_classes: set = set()
    traits: set = set()

    # grab a keystone client
    keystone = keystoneclient.Client(session=sess,
                                     interface=args.interface)

    if 'roles' in config:
        for role in config['roles']:
            if role:
                _seed('role', role.get('name', '?'), seed_role, role, keystone)

    if 'regions' in config:
        # seed parent regions
        for region in config['regions']:
            if 'parent_region' not in region:
                _seed('region', region.get('id', '?'), seed_region, region, keystone)
        # seed child regions
        for region in config['regions']:
            if 'parent_region' in region:
                _seed('region', region.get('id', '?'), seed_region, region, keystone)

    if 'services' in config:
        for service in config['services']:
            _seed('service', service.get('name', '?'), seed_service, service, keystone)

    if 'flavors' in config:
        seedable_flavors, flavor_resource_classes, flavor_missing_traits = \
            check_seedable_flavors_and_resourceclasses_and_traits(
                config['flavors'], sess, args)
        flavors.extend(seedable_flavors)
        resource_classes.update(flavor_resource_classes)
        traits.update(flavor_missing_traits)

    if 'traits' in config:
        traits.update(config['traits'])
        traits -= _get_available_traits(sess, args)

    for trait in traits:
        logging.info("seeding trait {}".format(trait))
        _seed('trait', trait, seed_trait, trait, args, sess)

    for flavor in flavors:
        _seed('flavor', flavor.get('name', '?'), seed_flavor, flavor, args, sess)

    if 'resource_classes' in config:
        resource_classes.update(config['resource_classes'])

    for resource_class in resource_classes:
        _seed('resource_class', resource_class, seed_resource_class, resource_class, args, sess)

    if 'domains' in config:
        for domain in config['domains']:
            _seed('domain', domain.get('name', '?'), seed_domain, domain, args, sess)

    if 'rbac_policies' in config:
        for rbac in config['rbac_policies']:
            _seed('rbac_policy', rbac.get('object_name', '?'), seed_rbac_policy, rbac, args, sess, keystone)

    # seed custom quota (nova only for now)
    if 'quota_class_sets' in config:
        _seed('quota_class_sets', 'default', seed_quota_class_sets, config['quota_class_sets'], sess)

    if 'share_types' in config:
        for share_type in config['share_types']:
            _seed('share_type', share_type.get('name', '?'), seed_share_type, share_type, args, sess, config)

    if 'role_inferences' in config:
        for role_inference in config['role_inferences']:
            if role_inference:
                _seed('role_inference', '%s->%s' % (role_inference.get('prior_role', '?'), role_inference.get('implied_role', '?')),
                      seed_role_inference, role_inference, keystone)

    if 'volume_types' in config:
        for volume_type in config['volume_types']:
            if volume_type:
                _seed('volume_type', volume_type.get('name', '?'), seed_volume_type, volume_type, args, sess)

    if _state.group_members:
        resolve_group_members(keystone)

    if _state.role_assignments:
        resolve_role_assignments(keystone)
