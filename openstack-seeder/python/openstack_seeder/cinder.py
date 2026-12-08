import logging

from cinderclient.v3 import client as cinderclient
from manilaclient.v2 import client as manilaclient
from manilaclient import api_versions

from openstack_seeder.utils import sanitize


def seed_volume_type(volume_type, args, sess):
    """seed a cinder volume type"""
    logging.debug("seeding volume-type %s" % volume_type)
    # intialize cinder client
    try:
        cinder = cinderclient.Client(
            session=sess, interface=args.interface, api_version="3.50")
    except Exception as e:
        logging.error("Fail to initialize cinder client: %s" % e)
        raise

    def get_type_by_name(name):
        for t in cinder.volume_types.list(is_public=volume_type['is_public']):
            if t.name == name:
                return t
        return None

    def update_type(vtype, volume_type):
        logging.debug("updating volume-type '%s'", volume_type['name'])
        cinder.volume_types.update(
            vtype, volume_type['name'], volume_type['description'], volume_type['is_public'])

    def create_type(volume_type):
        logging.debug("updating volume-type '%s'", volume_type['name'])
        vtype = cinder.volume_types.create(
            volume_type['name'], volume_type['description'], volume_type['is_public'])
        if 'extra_specs' in volume_type:
            extra_specs = volume_type.pop('extra_specs', None)
            if not isinstance(extra_specs, dict):
                logging.warn(
                    "skipping volume-type '%s', since it has invalid extra_specs" % volume_type)
            else:
                vtype.set_keys(extra_specs)

    vtype = get_type_by_name(volume_type['name'])
    if vtype:
        try:
            update_type(vtype, volume_type)
        except Exception as e:
            logging.error("Failed to update volume type %s: %s" %
                          (volume_type, e))
            raise
    else:
        try:
            create_type(volume_type)
        except Exception as e:
            logging.error("Failed to create volume type %s: %s" %
                          (volume_type, e))
            raise


def seed_project_share_types(project, share_types, args, sess):
    """
    seed a project share types
    """
    # intialize manila client
    try:
        api_version = api_versions.APIVersion("2.40")
        client = manilaclient.Client(session=sess, api_version=api_version)
        shareTypeManager = client.share_types
        shareTypeAccessManager = client.share_type_access
    except Exception as e:
        logging.error("Fail to initialize manila client: %s" % e)
        raise

    all_private_share_types = [t for t in shareTypeManager.list()
                               if t.is_public is False]
    validated_types = [t for t in all_private_share_types
                       if t.name in share_types]
    validated_type_names = [t.name for t in validated_types]

    for t in share_types:
        if t not in validated_type_names:
            logging.warn(
                'Share type `%s` does not exists or is not private', t)

    logging.info('Assign %s to project %s', validated_types, project.id)

    def list_type_projects(stype):
        return [l.project_id for l in shareTypeAccessManager.list(stype)]

    current_types = [t for t in all_private_share_types
                     if project.id in list_type_projects(t)]

    logging.info(current_types)

    to_add = [t for t in validated_types if t not in current_types]
    to_remove = [t for t in current_types if t not in validated_types]

    logging.info('add share types %s' % to_add)
    logging.info('remove share types %s' % to_remove)

    for t in to_remove:
        shareTypeAccessManager.remove_project_access(t, project.id)
    for t in to_add:
        shareTypeAccessManager.add_project_access(t, project.id)


def seed_share_type(sharetype, args, sess, config):
    """ seed manila share type """
    logging.debug("seeding Manila share type %s" % sharetype)

    # intialize manila client
    try:
        api_version = api_versions.APIVersion("2.40")
        client = manilaclient.Client(session=sess, api_version=api_version)
        manager = client.share_types
    except Exception as e:
        logging.error("Fail to initialize client: %s" % e)
        raise

    def get_type_by_name(name):
        opts = {'all_tenants': 1}
        for t in manager.list(search_opts=opts):
            if t.name == name:
                return t
        return None

    def validate_share_type(sharetype):
        sharetype = sanitize(sharetype, [
            'name', 'description', 'is_public', 'specs', 'extra_specs'])
        specs = sharetype.pop('specs')
        try:
            sharetype['extra_specs'].update(specs)
        except KeyError:
            sharetype['extra_specs'] = specs
        return sharetype

    def update_type(stype, extra_specs):
        to_be_unset = []
        for k in list(stype.extra_specs.keys()):
            if k not in list(extra_specs.keys()):
                to_be_unset.append(k)
        stype.unset_keys(to_be_unset)
        stype.set_keys(extra_specs)

    def create_type(sharetype):
        extra_specs = sharetype['extra_specs']
        try:
            dhss = extra_specs.pop('driver_handles_share_servers')
            sharetype['spec_driver_handles_share_servers'] = dhss
        except KeyError:
            pass
        try:
            snapshot_support = extra_specs.pop('snapshot_support')
            sharetype['spec_snapshot_support'] = snapshot_support
        except KeyError:
            pass
        sharetype['extra_specs'] = extra_specs
        try:
            manager.create(**sharetype)
        except:
            sharetype.pop('description')
            manager.create(**sharetype)

    # validation sharetype
    sharetype = validate_share_type(sharetype)
    logging.debug("Validated Manila share type %s" % sharetype)

    # update share type if exists
    stype = get_type_by_name(sharetype['name'])
    if stype:
        try:
            update_type(stype, sharetype['extra_specs'])
        except Exception as e:
            logging.error("Failed to update share type %s: %s" %
                          (sharetype, e))
            raise
    else:
        try:
            create_type(sharetype)
        except Exception as e:
            logging.error("Failed to create share type %s: %s" %
                          (sharetype, e))
            raise
