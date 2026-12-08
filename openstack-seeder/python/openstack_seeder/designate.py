import copy
import logging

from designateclient.v2 import client as designateclient
from keystoneauth1 import session
from keystoneauth1.loading import cli

from openstack_seeder.utils import sanitize


def seed_project_designate_quota(project, config, args):
    """
    Seeds designate quota for a project
    """

    # seed designate quota
    logging.debug(
        "seeding designate quota for project %s" % project.name)

    try:
        # the designate client needs a token scoped to a project.id
        # due to a crappy bugfix in https://review.openstack.org/#/c/187570/
        designate_args = copy.copy(args)
        designate_args.os_project_id = project.id
        designate_args.os_domain_id = None
        designate_args.os_domain_name = None
        plugin = cli.load_from_argparse_arguments(designate_args)
        sess = session.Session(auth=plugin,
                               user_agent='openstack-seeder',
                               verify=not args.insecure)

        designate = designateclient.Client(session=sess,
                                           endpoint_type=args.interface + 'URL',
                                           all_projects=True)

        result = designate.quotas.list(project.id)
        new_quota = {}
        for attr in list(config.keys()):
            if int(config[attr]) > int(result.get(attr, '')):
                logging.info(
                    "%s differs. set project %s designate quota to '%s'" % (
                        attr, project.name, config))
                new_quota[attr] = config[attr]
        if len(new_quota):
            designate.quotas.update(project.id, new_quota)

    except Exception as e:
        logging.error(
            "could not seed designate quota for project %s: %s" % (
                project.name, e))


def seed_project_dns_zones(project, zones, args):
    """
    Seed a projects designate zones and dependent objects
    """

    logging.debug("seeding dns zones of project %s" % project.name)

    try:
        # the designate client needs a token scoped to a project.id,
        # due to a crappy bugfix in https://review.openstack.org/#/c/187570/
        designate_args = copy.copy(args)
        designate_args.os_project_id = project.id
        designate_args.os_domain_id = None
        designate_args.os_domain_name = None
        plugin = cli.load_from_argparse_arguments(designate_args)
        sess = session.Session(auth=plugin,
                               user_agent='openstack-seeder',
                               verify=not args.insecure)

        designate = designateclient.Client(session=sess,
                                           endpoint_type=args.interface + 'URL',
                                           all_projects=True)

        for zone in zones:
            recordsets = zone.pop('recordsets', None)

            zone = sanitize(zone, (
                'name', 'email', 'ttl', 'description', 'masters',
                'type'))

            if 'name' not in zone or not zone['name']:
                logging.warn(
                    "skipping dns zone '%s/%s', since it is misconfigured" % (
                        project.name, zone))
                continue

            try:
                resource = designate.zones.get(zone['name'])
                for attr in list(zone.keys()):
                    if zone[attr] != resource.get(attr, ''):
                        logging.info(
                            "%s differs. update dns zone'%s/%s'" % (
                                attr, project.name, zone['name']))
                        designate.zones.update(resource['id'], zone)
                        break
            except designateclient.exceptions.NotFound:
                logging.info(
                    "create dns zone '%s/%s'" % (
                        project.name, zone['name']))
                # wtf
                if 'type' in zone:
                    zone['type_'] = zone.pop('type')
                resource = designate.zones.create(zone.pop('name'),
                                                  **zone)

            if recordsets:
                seed_dns_zone_recordsets(resource, recordsets,
                                         designate)

    except Exception as e:
        logging.error("could not seed project dns zones %s: %s" % (
            project.name, e))


def seed_dns_zone_recordsets(zone, recordsets, designate):
    """
    seed a designate zones recordsets
    """

    logging.debug("seeding recordsets of dns zones %s" % zone['name'])

    for recordset in recordsets:
        try:
            # records = recordset.pop('records', None)

            recordset = sanitize(recordset, (
                'name', 'ttl', 'description', 'type', 'records'))

            if 'name' not in recordset or not recordset['name']:
                logging.warn(
                    "skipping recordset %s of dns zone %s, since it is misconfigured" % (
                        recordset, zone['name']))
                continue
            if 'type' not in recordset or not recordset['type']:
                logging.warn(
                    "skipping recordset %s of dns zone %s, since it is misconfigured" % (
                        recordset, zone['name']))
                continue

            query = {'name': recordset['name'],
                     'type': recordset['type']}
            result = designate.recordsets.list(zone['id'],
                                               criterion=query)
            if not result:
                logging.info(
                    "create dns zones %s recordset %s" % (
                        zone['name'], recordset['name']))
                designate.recordsets.create(zone['id'],
                                            recordset['name'],
                                            recordset['type'],
                                            recordset['records'],
                                            description=recordset.get(
                                                'description'),
                                            ttl=recordset.get('ttl'))
            else:
                resource = result[0]
                for attr in list(recordset.keys()):
                    if attr == 'records':
                        for record in recordset['records']:
                            if record not in resource.get('records',
                                                          []):
                                logging.info(
                                    "update dns zone %s recordset %s record %s" % (
                                        zone['name'], recordset['name'],
                                        record))
                                designate.recordsets.update(zone['id'],
                                                            resource['id'],
                                                            recordset)
                                break
                    elif recordset[attr] != resource.get(attr, ''):
                        logging.info(
                            "%s differs. update dns zone'%s recordset %s'" % (
                                attr, zone['name'], recordset['name']))
                        designate.recordsets.update(zone['id'],
                                                    resource['id'],
                                                    recordset)
                        break

        except Exception as e:
            logging.error(
                "could not seed dns zone %s recordsets: %s" % (
                    zone['name'], e))


def seed_project_tsig_keys(project, keys, args):
    """
    Seed a projects designate tsig keys
    """

    logging.debug("seeding dns tsig keys of project %s" % project.name)

    try:
        # the designate client needs a token scoped to a project.id,
        # due to a crappy bugfix in https://review.openstack.org/#/c/187570/
        designate_args = copy.copy(args)
        designate_args.os_project_id = project.id
        designate_args.os_domain_id = None
        designate_args.os_domain_name = None
        plugin = cli.load_from_argparse_arguments(designate_args)
        sess = session.Session(auth=plugin,
                               user_agent='openstack-seeder',
                               verify=not args.insecure)
        designate = designateclient.Client(session=sess,
                                           endpoint_type=args.interface + 'URL',
                                           all_projects=True)

        for key in keys:
            key = sanitize(key, (
                'name', 'algorithm', 'secret', 'scope', 'resource_id'))

            if 'name' not in key or not key['name']:
                logging.warn(
                    "skipping dns tsig key '%s/%s', since it is misconfigured" % (
                        project.name, key))
                continue
            try:
                resource = designate.tsigkeys.get(key['name'])
                for attr in list(key.keys()):
                    if key[attr] != resource.get(attr, ''):
                        logging.info(
                            "%s differs. update dns tsig key '%s/%s'" % (
                                attr, project.name, key['name']))
                        designate.tsigkeys.update(resource['id'], key)
                        break
            except designateclient.exceptions.NotFound:
                logging.info(
                    "create dns tsig key '%s/%s'" % (
                        project.name, key['name']))
                designate.tsigkeys.create(key.pop('name'), **key)

    except Exception as e:
        logging.error("could not seed project dns tsig keys %s: %s" % (
            project.name, e))
