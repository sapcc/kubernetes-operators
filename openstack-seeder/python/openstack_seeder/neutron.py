import logging
import re

from keystoneclient import exceptions
from keystoneclient.v3 import client as keystoneclient
from neutronclient.v2_0 import client as neutronclient

import openstack_seeder.utils as _state
from openstack_seeder.utils import (
    sanitize, get_project_id, get_network_id, get_subnet_id, get_subnetpool_id,
)


def seed_project_endpoints(project, endpoints, keystone):
    """ seed a keystone projects endpoints (OS-EP-FILTER)"""
    logging.debug(
        "seeding project endpoint %s %s" % (project.name, endpoints))

    for name, endpoint in endpoints.items():
        if 'endpoint_id' in endpoint:
            try:
                ep = keystone.endpoints.find(id=endpoint['endpoint_id'])
                try:
                    keystone.endpoint_filter.check_endpoint_in_project(
                        project,
                        ep)
                except exceptions.NotFound:
                    logging.info(
                        "add project endpoint '%s %s'" % (
                            project.name, ep))
                    keystone.endpoint_filter.add_endpoint_to_project(
                        project,
                        ep)
            except exceptions.NotFound as e:
                logging.error(
                    'could not configure project endpoints for %s: endpoint %s not found: %s' % (
                        project.name, endpoint, e))
        else:
            try:
                svc = keystone.services.find(name=endpoint['service'])
                result = keystone.endpoints.list(service=svc.id,
                                                 region_id=endpoint[
                                                     'region'])
                for ep in result:
                    try:
                        keystone.endpoint_filter.check_endpoint_in_project(
                            project, ep)
                    except exceptions.NotFound:
                        logging.info(
                            "add project endpoint '%s %s'" % (
                                project.name, ep))
                        keystone.endpoint_filter.add_endpoint_to_project(
                            project,
                            ep)
                    except Exception as e:
                        logging.error(
                            'could not configure project endpoints for %s: endpoint %s not found: %s' % (
                                project.name, ep, e))
            except exceptions.NotFound as e:
                logging.error(
                    'could not configure project endpoints for %s: service %s not found: %s' % (
                        project.name, endpoint, e))
                raise


def seed_projects(domain, projects, args, sess):
    """
    seed keystone projects and their dependant objects
    """

    logging.debug("seeding projects %s %s" % (domain.name, projects))

    # grab a keystone client
    keystone = keystoneclient.Client(session=sess,
                                     interface=args.interface)

    for project in projects:
        ra = None
        if 'role_assignments' in project:
            ra = project.pop('role_assignments', None)
        endpoints = None
        if 'project_endpoints' in project:
            endpoints = project.pop('project_endpoints', None)

        network_quota = None
        if 'network_quota' in project:
            network_quota = project.pop('network_quota', None)

        address_scopes = None
        if 'address_scopes' in project:
            address_scopes = project.pop('address_scopes', None)

        subnet_pools = None
        if 'subnet_pools' in project:
            subnet_pools = project.pop('subnet_pools', None)

        networks = None
        if 'networks' in project:
            networks = project.pop('networks', None)

        routers = None
        if 'routers' in project:
            routers = project.pop('routers', None)

        swift = project.pop('swift', None)

        dns_quota = project.pop('dns_quota', None)

        dns_zones = project.pop('dns_zones', None)

        dns_tsig_keys = project.pop('dns_tsigkeys', None)

        ec2_creds = project.pop('ec2_creds', None)

        flavors = project.pop('flavors', None)

        share_types = project.pop('share_types', None)

        bgpvpns = project.pop('bgpvpns', None)

        project = sanitize(project,
                           ('name', 'description', 'enabled', 'parent'))

        if 'name' not in project or not project['name']:
            logging.warn(
                "skipping project '%s/%s', since it is misconfigured" % (
                    domain.name, project))
            continue

        # resolve parent project if specified
        if 'parent' in project:
            parent_id = get_project_id(domain.name, project['parent'],
                                       keystone)
            if not parent_id:
                logging.warn(
                    "skipping project '%s/%s', since its parent project is missing" % (
                        domain.name, project))
                continue
            else:
                project['parent_id'] = parent_id

        project.pop('parent', None)

        result = keystone.projects.list(domain=domain.id,
                                        name=project['name'])
        if not result:
            logging.info(
                "create project '%s/%s'" % (
                    domain.name, project['name']))
            resource = keystone.projects.create(domain=domain,
                                                **project)
        else:
            resource = result[0]
            for attr in list(project.keys()):
                if project[attr] != resource._info.get(attr, ''):
                    logging.info(
                        "%s differs. update project '%s/%s'" % (
                            attr, domain.name, project['name']))
                    keystone.projects.update(resource.id, **project)
                    break

        # cache the project id
        if domain.name not in _state.project_cache:
            _state.project_cache[domain.name] = {}
        _state.project_cache[domain.name][resource.name] = resource.id

        # seed the projects endpoints
        if endpoints:
            seed_project_endpoints(resource, endpoints, keystone)

        # add the projects role assignments to the list to be resolved later on
        if ra:
            for role in ra:
                assignment = dict()
                assignment['role'] = role['role']
                assignment['project'] = '%s@%s' % (
                    project['name'], domain.name)
                if 'user' in role:
                    if '@' in role['user']:
                        assignment['user'] = role['user']
                    else:
                        assignment['user'] = '%s@%s' % (
                            role['user'], domain.name)
                elif 'group' in role:
                    if '@' in role['group']:
                        assignment['group'] = role['group']
                    else:
                        assignment['group'] = '%s@%s' % (
                            role['group'], domain.name)
                if 'inherited' in role:
                    assignment['inherited'] = role['inherited']
                _state.role_assignments.append(assignment)

        # seed the projects network quota
        if network_quota:
            limes = keystone.services.list(name='limes')
            # only seed network quota if limes is not available
            if not len(limes):
                seed_project_network_quota(resource, network_quota, args,
                                           sess)

        # seed the projects network address scopes
        if address_scopes:
            seed_project_address_scopes(resource, address_scopes, args,
                                        sess)

        # seed the projects network subnet-pools
        if subnet_pools:
            seed_project_subnet_pools(resource, subnet_pools, args,
                                      sess)

        # seed the projects networks
        if networks:
            seed_project_networks(resource, networks, args, sess)

        # seed the projects routers
        if routers:
            seed_project_routers(resource, routers, args, sess)

        # seed swift account
        if swift:
            from openstack_seeder.swift import seed_swift
            seed_swift(resource, swift, args, sess)

        # seed designate quota
        if dns_quota:
            limes = keystone.services.list(name='limes')
            # only seed dns quota if limes is not available
            if not len(limes):
                from openstack_seeder.designate import seed_project_designate_quota
                seed_project_designate_quota(resource, dns_quota, args)

        # seed designate zone
        if dns_zones:
            from openstack_seeder.designate import seed_project_dns_zones
            seed_project_dns_zones(resource, dns_zones, args)

        # seed designate tsig keys
        if dns_tsig_keys:
            from openstack_seeder.designate import seed_project_tsig_keys
            seed_project_tsig_keys(resource, dns_tsig_keys, args)

        if ec2_creds:
            from openstack_seeder.ec2 import seed_project_ec2_creds
            seed_project_ec2_creds(resource, domain, ec2_creds, args, sess)

        # seed flavors
        if flavors:
            from openstack_seeder.nova import seed_project_flavors
            seed_project_flavors(resource, flavors, args, sess)

        if share_types:
            from openstack_seeder.cinder import seed_project_share_types
            seed_project_share_types(resource, share_types, args, sess)

        if bgpvpns:
            seed_project_bgpvpns(resource, bgpvpns, args, sess)


def seed_project_network_quota(project, quota, args, sess):
    """
    seed a projects network quota
    """

    logging.debug("seeding network-quota of project %s" % project.name)

    # grab a neutron client
    neutron = neutronclient.Client(session=sess,
                                   interface=args.interface)

    quota = sanitize(quota, (
        'floatingip', 'healthmonitor', 'l7policy', 'listener',
        'loadbalancer',
        'network', 'pool', 'port', 'rbac_policy', 'router',
        'security_group',
        'security_group_rule', 'subnet', 'subnetpool', 'bgpvpn'))

    body = {'quota': quota.copy()}
    result = neutron.show_quota(project.id)
    if not result or not result['quota']:
        logging.info(
            "set project %s network quota to '%s'" % (
                project.name, quota))
        neutron.update_quota(project.id, body)
    else:
        resource = result['quota']
        new_quota = {}
        for attr in list(quota.keys()):
            if int(quota[attr]) > int(resource.get(attr, '')):
                logging.info(
                    "%s differs. set project %s network quota to '%s'" % (
                        attr, project.name, quota[attr]))
                new_quota[attr] = quota[attr]
        if len(new_quota):
            neutron.update_quota(project.id, {'quota': new_quota})


def seed_project_bgpvpns(project, bgpvpns, args, sess):
    """
    seed a projects neutron BGPVPNs and dependent objects
    """

    logging.debug("seeding bgpvpns of project %s" % project.name)

    # grab a neutron client
    neutron = neutronclient.Client(session=sess,
                                   interface=args.interface)

    for bgpvpn in bgpvpns:
        try:
            bgpvpn = sanitize(bgpvpn, ('name', 'import_targets',
                                       'export_targets', 'route_targets'))
            # check required parameters
            if not bgpvpn.get('name'):
                logging.warn(
                    "skipping bgpvpn '%s/%s', since it is misconfigured in "
                    "option 'name'" % (project.name, bgpvpn))
                continue
            if isinstance(bgpvpn.get('import_targets', []), list):
                logging.warn(
                    "skipping bgpvpn '%s/%s', since it is misconfigured in "
                    "option 'import_targets'" % (project.name, bgpvpn))
                continue
            if isinstance(bgpvpn.get('export_targets', []), list):
                logging.warn(
                    "skipping bgpvpn '%s/%s', since it is misconfigured in "
                    "option 'export_targets'" % (project.name, bgpvpn))
                continue
            if isinstance(bgpvpn.get('route_targets', []), list):
                logging.warn(
                    "skipping bgpvpn '%s/%s', since it is misconfigured in "
                    "option 'route_targets'" % (project.name, bgpvpn))
                continue

            body = {'bgpvpn': bgpvpn.copy()}
            body['bgpvpn']['tenant_id'] = project.id

            # check if the bgpvpn already exists
            query = {'tenant_id': project.id, 'name': bgpvpn['name']}
            result = neutron.list_bgpvpns(retrieve_all=True, **query)
            if not result or not result['bgpvpns']:
                logging.info(
                    "create bgpvpn '%s/%s'" % (project.name, bgpvpn['name']))
                result = neutron.create_bgpvpn(body)
                resource = result['bgpvpn']
            else:
                resource = result['bgpvpn'][0]
                for attr in list(bgpvpn.keys()):
                    if bgpvpn[attr] != resource.get(attr, ''):
                        logging.info(
                            "%s differs. update bgpvpn '%s/%s'" % (
                                attr, project.name, bgpvpn['name']))
                        # drop read-only attributes
                        body['bgpvpn'].pop('tenant_id', None)
                        neutron.update_bgpvpn(resource['id'], body)
                        break
        except Exception as e:
            logging.error("could not seed bgpvpn %s/%s: %s" % (
                project.name, bgpvpn['name'], e))
            raise


def seed_project_address_scopes(project, address_scopes, args, sess):
    """
    seed a projects neutron address scopes and dependent objects
    """

    logging.debug("seeding address-scopes of project %s" % project.name)

    # grab a neutron client
    neutron = neutronclient.Client(session=sess,
                                   interface=args.interface)

    for scope in address_scopes:
        try:
            subnet_pools = None
            if 'subnet_pools' in scope:
                subnet_pools = scope.pop('subnet_pools', None)

            scope = sanitize(scope, ('name', 'ip_version', 'shared'))

            if 'name' not in scope or not scope['name']:
                logging.warn(
                    "skipping address-scope '%s/%s', since it is misconfigured" % (
                        project.name, scope))
                continue

            body = {'address_scope': scope.copy()}
            body['address_scope']['tenant_id'] = project.id
            query = {'tenant_id': project.id, 'name': scope['name']}
            result = neutron.list_address_scopes(retrieve_all=True,
                                                 **query)
            if not result or not result['address_scopes']:
                logging.info(
                    "create address-scope '%s/%s'" % (
                        project.name, scope['name']))
                result = neutron.create_address_scope(body)
                resource = result['address_scope']
            else:
                resource = result['address_scopes'][0]
                for attr in list(scope.keys()):
                    if scope[attr] != resource.get(attr, ''):
                        logging.info(
                            "%s differs. update address-scope '%s/%s'" % (
                                attr, project.name, scope['name']))
                        # drop read-only attributes
                        body['address_scope'].pop('tenant_id', None)
                        body['address_scope'].pop('ip_version', None)
                        neutron.update_address_scope(resource['id'],
                                                     body)
                        break

            if subnet_pools:
                kvargs = {'address_scope_id': resource['id']}
                seed_project_subnet_pools(project, subnet_pools, args,
                                          sess,
                                          **kvargs)
        except Exception as e:
            logging.error("could not seed address scope %s/%s: %s" % (
                project.name, scope['name'], e))
            raise


def seed_project_subnet_pools(project, subnet_pools, args, sess,
                              **kvargs):
    logging.debug(
        "seeding subnet-pools of project %s" % project.name)

    # grab a neutron client
    neutron = neutronclient.Client(session=sess,
                                   interface=args.interface)

    for subnet_pool in subnet_pools:
        tags = subnet_pool.pop('tags', None)
        try:
            subnet_pool = sanitize(subnet_pool, (
                'name', 'default_quota', 'prefixes', 'min_prefixlen',
                'shared',
                'default_prefixlen', 'max_prefixlen', 'description',
                'address_scope_id', 'is_default'))

            if 'name' not in subnet_pool or not subnet_pool['name']:
                logging.warn(
                    "skipping subnet-pool '%s/%s', since it is misconfigured" % (
                        project.name, subnet_pool))
                continue

            if kvargs:
                subnet_pool = dict(
                    list(subnet_pool.items()) + list(kvargs.items()))

            body = {'subnetpool': subnet_pool.copy()}
            body['subnetpool']['tenant_id'] = project.id

            query = {'tenant_id': project.id,
                     'name': subnet_pool['name']}
            result = neutron.list_subnetpools(retrieve_all=True,
                                              **query)
            if not result or not result['subnetpools']:
                logging.info(
                    "create subnet-pool '%s/%s'" % (
                        project.name, subnet_pool['name']))
                result = neutron.create_subnetpool(body)
                # cache the subnetpool-id
                if project.id not in _state.subnetpool_cache:
                    _state.subnetpool_cache[project.id] = {}
                _state.subnetpool_cache[project.id][subnet_pool['name']] = \
                    result['subnetpool']['id']
                resource = result['subnetpool']
            else:
                resource = result['subnetpools'][0]
                # cache the subnetpool-id
                if project.id not in _state.subnetpool_cache:
                    _state.subnetpool_cache[project.id] = {}
                _state.subnetpool_cache[project.id][subnet_pool['name']] = \
                    resource['id']

                for attr in list(subnet_pool.keys()):
                    if attr == 'prefixes':
                        for prefix in subnet_pool['prefixes']:
                            if prefix not in resource.get('prefixes',
                                                          []):
                                logging.info(
                                    "update subnet-pool prefixes '%s/%s'" % (
                                        project.name,
                                        subnet_pool['name']))
                                # drop read-only attributes
                                body['subnetpool'].pop('tenant_id',
                                                       None)
                                body['subnetpool'].pop('shared', None)
                                neutron.update_subnetpool(
                                    resource['id'], body)
                                break
                    else:
                        # a hacky comparison due to the neutron api not dealing with string/int attributes consistently
                        if str(subnet_pool[attr]) != str(
                                resource.get(attr, '')):
                            logging.info(
                                "%s differs. update subnet-pool'%s/%s'" % (
                                    attr, project.name,
                                    subnet_pool['name']))
                            # drop read-only attributes
                            body['subnetpool'].pop('tenant_id', None)
                            body['subnetpool'].pop('shared', None)
                            neutron.update_subnetpool(resource['id'],
                                                      body)
                            break
                if tags:
                    seed_neutron_tags('subnetpool', resource, tags, args, sess)
        except Exception as e:
            logging.error("could not seed subnet pool %s/%s: %s" % (
                project.name, subnet_pool['name'], e))
            raise


def seed_project_networks(project, networks, args, sess):
    """
    seed a projects neutron networks and dependent objects
    """

    # network attribute name mappings
    rename = {'router_external': 'router:external',
              'provider_network_type': 'provider:network_type',
              'provider_physical_network': 'provider:physical_network',
              'provider_segmentation_id': 'provider:segmentation_id'}

    logging.debug("seeding networks of project %s" % project.name)

    # grab a neutron client
    neutron = neutronclient.Client(session=sess,
                                   interface=args.interface)

    for network in networks:
        try:
            subnets = network.pop('subnets', None)

            tags = network.pop('tags', None)

            # rename some yaml unfriendly network attributes
            for key, value in list(rename.items()):
                if key in network:
                    network[value] = network.pop(key)

            network = sanitize(network, (
                'name', 'admin_state_up', 'port_security_enabled',
                'provider:network_type', 'provider:physical_network',
                'provider:segmentation_id', 'qos_policy_id',
                'router:external',
                'shared', 'vlan_transparent', 'description',
                'availability_zone_hints'))

            if 'name' not in network or not network['name']:
                logging.warn(
                    "skipping network '%s/%s', since it is misconfigured" % (
                        project.name, network))
                continue

            body = {'network': network.copy()}
            body['network']['tenant_id'] = project.id
            query = {'tenant_id': project.id, 'name': network['name']}
            result = neutron.list_networks(retrieve_all=True, **query)
            if not result or not result['networks']:
                logging.info(
                    "create network '%s/%s'" % (
                        project.name, network['name']))
                result = neutron.create_network(body)
                resource = result['network']
            else:
                resource = result['networks'][0]
                for attr in list(network.keys()):
                    if network[attr] != resource.get(attr, ''):
                        logging.info(
                            "%s differs. update network'%s/%s'" % (
                                attr, project.name, network['name']))
                        # drop read-only attributes
                        body['network'].pop('tenant_id', None)
                        neutron.update_network(resource['id'], body)
                        break

            if tags:
                seed_neutron_tags('network', resource, tags, args, sess)

            if subnets:
                seed_network_subnets(resource, subnets, args, sess)
        except Exception as e:
            logging.error("could not seed network %s/%s: %s" % (
                project.name, network['name'], e))
            raise


def seed_project_routers(project, routers, args, sess):
    """
    seed a projects neutron routers and dependent objects
    """

    def external_fixed_ip_subnets_differ(desired, actual):
        subnets = {}
        for subnet in actual:
            subnets[subnet['subnet_id']] = subnet['ip_address']

        for entry in desired:
            if 'subnet_id' in entry:
                if not entry['subnet_id'] in subnets:
                    return True

        return False

    regex = r"^([^@]+)@([^@]+)@([^@]+)$"

    logging.debug("seeding routers of project %s" % project.name)

    # grab a neutron client
    neutron = neutronclient.Client(session=sess,
                                   interface=args.interface)

    # grab a keystone client
    keystone = keystoneclient.Client(session=sess,
                                     interface=args.interface)

    for router in routers:
        try:
            interfaces = None
            if 'interfaces' in router:
                interfaces = router.pop('interfaces', None)

            router = sanitize(router, (
                'name', 'admin_state_up', 'description',
                'external_gateway_info', 'distributed', 'ha',
                'availability_zone_hints', 'flavor_id',
                'service_type_id', 'routes'))

            if 'name' not in router or not router['name']:
                logging.warn(
                    "skipping router '%s %s', since it is misconfigured" % (
                        project.name, router))
                continue

            if 'external_gateway_info' in router:
                # lookup network-id
                if 'network' in router['external_gateway_info']:
                    network_id = None

                    # network@project@domain ?
                    match = re.match(regex,
                                     router['external_gateway_info'][
                                         'network'])
                    if match:
                        project_id = get_project_id(match.group(3),
                                                    match.group(2),
                                                    keystone)
                        if project_id:
                            network_id = get_network_id(project_id,
                                                        match.group(1),
                                                        neutron)
                    else:
                        # network of this project
                        network_id = get_network_id(project.id, router[
                            'external_gateway_info']['network'],
                            neutron)
                    if not network_id:
                        logging.warn(
                            "skipping router '%s/%s': external_gateway_info.network %s not found" % (
                                project.name, router['name'],
                                router['external_gateway_info'][
                                    'network']))
                        continue
                    router['external_gateway_info'][
                        'network_id'] = network_id
                    router['external_gateway_info'].pop('network', None)

                if 'external_fixed_ips' in router[
                        'external_gateway_info']:
                    for index, efi in enumerate(
                            router['external_gateway_info'][
                                'external_fixed_ips']):
                        if 'subnet' in efi:
                            subnet_id = None

                            # subnet@project@domain ?
                            match = re.match(regex, efi['subnet'])
                            if match:
                                project_id = get_project_id(
                                    match.group(3), match.group(2),
                                    keystone)
                                if project_id:
                                    subnet_id = get_subnet_id(
                                        project_id, match.group(1),
                                        neutron)
                            else:
                                # subnet of this project
                                subnet_id = get_subnet_id(project.id,
                                                          efi['subnet'],
                                                          neutron)
                            if not subnet_id:
                                logging.warn(
                                    "skipping router '%s/%s': external_gateway_info.external_fixed_ips.subnet %s not found" % (
                                        project.name, router['name'],
                                        efi['subnet']))
                                continue
                            efi['subnet_id'] = subnet_id
                            efi.pop('subnet', None)
                        router['external_gateway_info'][
                            'external_fixed_ips'][index] = sanitize(efi,
                                                                    ('subnet_id',
                                                                     'ip_address'))

                router['external_gateway_info'] = sanitize(
                    router['external_gateway_info'],
                    ('network_id', 'enable_snat', 'external_fixed_ips'))

            body = {'router': router.copy()}
            body['router']['tenant_id'] = project.id
            query = {'tenant_id': project.id, 'name': router['name']}
            result = neutron.list_routers(retrieve_all=True, **query)
            if not result or not result['routers']:
                logging.info(
                    "create router '%s/%s': %s" % (
                        project.name, router['name'], body))
                result = neutron.create_router(body)
                resource = result['router']
            else:
                resource = result['routers'][0]
                update = False

                for attr in list(router.keys()):
                    if attr == 'external_gateway_info':
                        if 'network_id' in router[attr] and resource.get(attr, ''):
                            if router[attr]['network_id'] != \
                                    resource[attr]['network_id']:
                                update = True

                        if ('external_fixed_ips' in router[
                            'external_gateway_info'] and
                                external_fixed_ip_subnets_differ(
                                    router['external_gateway_info'][
                                        'external_fixed_ips'],
                                    resource['external_gateway_info'][
                                        'external_fixed_ips'])):
                            update = True
                    elif router[attr] != resource.get(attr, ''):
                        update = True

                if update:
                    logging.info("update router '%s/%s': %s" % (
                        project.name, router['name'], body))
                    # drop read-only attributes
                    body['router'].pop('tenant_id', None)
                    result = neutron.update_router(resource['id'], body)
                    resource = result['router']

            if interfaces:
                seed_router_interfaces(resource, interfaces, args, sess)
        except Exception as e:
            logging.error("could not seed router %s/%s: %s" % (
                project.name, router['name'], e))
            raise


def seed_router_interfaces(router, interfaces, args, sess):
    """
    seed a routers interfaces (routes)
    """

    logging.debug("seeding interfaces of router %s" % router['name'])

    # grab a neutron client
    neutron = neutronclient.Client(session=sess,
                                   interface=args.interface)

    # grab a keystone client
    keystone = keystoneclient.Client(session=sess,
                                     interface=args.interface)

    for interface in interfaces:
        if 'subnet' in interface:
            subnet_id = None
            # subnet@project@domain ?
            if '@' in interface['subnet']:
                parts = interface['subnet'].split('@')
                if len(parts) > 2:
                    project_id = get_project_id(parts[2], parts[1],
                                                keystone)
                    if project_id:
                        subnet_id = get_subnet_id(project_id, parts[0],
                                                  neutron)
            else:
                # lookup subnet-id
                subnet_id = get_subnet_id(router['tenant_id'],
                                          interface['subnet'], neutron)

            if subnet_id:
                interface['subnet_id'] = subnet_id

        interface = sanitize(interface, ('subnet_id', 'port_id'))

        if 'subnet_id' not in interface and 'port_id' not in interface:
            logging.warn(
                "skipping router interface '%s/%s', since it is misconfigured" % (
                    router['name'], interface))
            continue

        # check if the interface is already configured for the router
        query = {'device_id': router['id']}
        result = neutron.list_ports(retrieve_all=True, **query)
        found = False
        for port in result['ports']:
            if 'port_id' in interface and port['id'] == interface['port_id']:
                found = True
                break
            elif 'subnet_id' in interface:
                for ip in port['fixed_ips']:
                    if 'subnet_id' in ip and ip['subnet_id'] == \
                            interface['subnet_id']:
                        found = True
                        break
            if found:
                break

        if found:
            continue

        # add router interface
        neutron.add_interface_router(router['id'], interface)
        logging.info("added interface %s to router'%s'" % (
            interface, router['name']))


def seed_neutron_tags(tag_resource, resource, tags, args, sess):
    """
    seed neutron tags
    """

    logging.debug("seeding tags of {} '{}'".format(tag_resource, resource['name']))

    # grab a neutron client
    neutron = neutronclient.Client(session=sess,
                                   interface=args.interface)

    for tag in tags:
        if not tag or len(tag) > 60:
            logging.warn(
                "skipping tag '{}/{}', since it is invalid".format(resource['name'], tag))
            continue

        if tag not in resource['tags']:
            logging.info(
                "adding tag {} to network '{}'".format(tag, resource['name']))
            neutron.add_tag(tag_resource, resource['id'], tag)


def seed_network_subnets(network, subnets, args, sess):
    """
    seed neutron subnets of a network
    """

    logging.debug("seeding subnets of network %s" % network['name'])

    # grab a neutron client
    neutron = neutronclient.Client(session=sess,
                                   interface=args.interface)

    for subnet in subnets:
        # lookup subnetpool-id
        if 'subnetpool' in subnet:
            subnet['subnetpool_id'] = get_subnetpool_id(
                network['tenant_id'],
                subnet['subnetpool'],
                neutron)
            if not subnet['subnetpool_id']:
                logging.warn(
                    "skipping subnet '%s/%s', since its subnetpool is invalid" % (
                        network['name'], subnet))
                continue
            subnet.pop('subnetpool', None)

        subnet = sanitize(subnet, (
            'name', 'enable_dhcp', 'dns_nameservers',
            'allocation_pools', 'host_routes', 'ip_version',
            'gateway_ip', 'cidr', 'prefixlen', 'subnetpool_id',
            'description'))

        if 'name' not in subnet or not subnet['name']:
            logging.warn(
                "skipping subnet '%s/%s', since it is misconfigured" % (
                    network['name'], subnet))
            continue

        if 'gateway_ip' in subnet and subnet['gateway_ip'] == 'null':
            subnet['gateway_ip'] = None

        body = {'subnet': subnet.copy()}
        body['subnet']['network_id'] = network['id']
        body['subnet']['tenant_id'] = network['tenant_id']

        query = {'network_id': network['id'], 'name': subnet['name']}
        result = neutron.list_subnets(retrieve_all=True, **query)
        if not result or not result['subnets']:
            logging.info(
                "create subnet '%s/%s'" % (
                    network['name'], subnet['name']))
            neutron.create_subnet(body)
        else:
            resource = result['subnets'][0]
            for attr in list(subnet.keys()):
                if subnet[attr] != resource.get(attr, ''):
                    logging.info(
                        "%s differs. update subnet'%s/%s'" % (
                            attr, network['name'], subnet['name']))
                    # drop read-only attributes
                    body['subnet'].pop('cidr', None)
                    body['subnet'].pop('segment_id', None)
                    body['subnet'].pop('tenant_id', None)
                    body['subnet'].pop('network_id', None)
                    body['subnet'].pop('subnetpool_id', None)
                    body['subnet'].pop('ip_version', None)
                    body['subnet'].pop('prefixlen', None)
                    neutron.update_subnet(resource['id'], body)
                    break


def seed_rbac_policy(rbac, args, sess, keystone):
    """ seed a neutron rbac-policy """

    object_name_regex = r"^([^@]+)@([^@]+)@([^@]+)$"
    target_name_regex = r"^([^@]+)@([^@]+)$"

    logging.debug("seeding rbac-policy %s" % rbac)

    # grab a neutron client
    neutron = neutronclient.Client(session=sess, interface=args.interface)

    rbac = sanitize(rbac, ('object_type', 'object_name', 'object_id',
                    'action', 'target_tenant_name', 'target_tenant'))

    try:
        if 'object_type' not in rbac or not rbac['object_type'] or rbac['object_type'] != 'network':
            logging.warn(
                "skipping rbac-policy '%s', since object_type is missing" % rbac)
            return
        if 'object_name' not in rbac or not rbac['object_name']:
            logging.warn(
                "skipping rbac-policy '%s', since object_name is missing" % rbac)
            return
        # network@project@domain ?
        network_id = None
        match = re.match(object_name_regex, rbac['object_name'])
        if match:
            project_id = get_project_id(
                match.group(3), match.group(2), keystone)
            if project_id:
                network_id = get_network_id(
                    project_id, match.group(1), neutron)
        if not network_id:
            logging.warn(
                "skipping rbac-policy '%s': could not locate object_name" % rbac)
            return
        rbac['object_id'] = network_id
        rbac.pop('object_name', None)

        if 'target_tenant_name' not in rbac or not rbac['target_tenant_name']:
            logging.warn(
                "skipping rbac-policy '%s', since target_tenant_name is missing" % rbac)
            return
        # project@domain ?
        project_id = None
        match = re.match(target_name_regex, rbac['target_tenant_name'])
        if match:
            project_id = get_project_id(
                match.group(2), match.group(1), keystone)
        if not project_id:
            logging.warn(
                "skipping rbac-policy '%s': could not locate target_tenant_name" % rbac)
            return
        rbac['target_tenant'] = project_id
        rbac.pop('target_tenant_name', None)

        try:
            query = {'object_id': rbac['object_id'], 'object_type': rbac['object_type'], 'action': rbac['action'],
                     'target_tenant': rbac['target_tenant']}
            result = neutron.list_rbac_policies(retrieve_all=True, **query)
        except exceptions.NotFound:
            result = None

        if not result or not result['rbac_policies']:
            body = {'rbac_policy': rbac.copy()}

            logging.info("create rbac-policy '%s'" % rbac)
            neutron.create_rbac_policy(body=body)

    except Exception as e:
        logging.error("could not seed rbac-policy %s: %s" % (rbac, e))
        raise
