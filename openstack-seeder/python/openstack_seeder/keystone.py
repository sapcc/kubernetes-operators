import logging

from keystoneclient import exceptions
from keystoneclient.v3 import client as keystoneclient

import openstack_seeder.utils as _state
from openstack_seeder.utils import (
    sanitize, redact, get_role_id, get_domain_id, get_project_id,
    get_user_id, get_group_id,
)


def seed_role(role, keystone):
    """ seed a keystone role """
    logging.debug("seeding role %s" % role)

    role = sanitize(role, ('name', 'description', 'domainId'))

    # todo: role.domainId ?
    if 'domainId' in role:
        result = keystone.roles.list(
            name=role['name'], domain=role['domainId'])
    else:
        result = keystone.roles.list(name=role['name'])
    if not result:
        logging.info("create role '%s'" % role)
        resource = keystone.roles.create(**role)
    else:
        resource = result[0]
        for attr in list(role.keys()):
            if role[attr] != resource._info.get(attr, ''):
                logging.info(
                    "%s differs. update role '%s'" % (attr, role))
                keystone.roles.update(resource.id, **role)
                break

    # todo: role.domainId ?
    _state.role_cache[resource.name] = resource.id


def seed_role_inference(role_inference, keystone):
    """ seed a keystone role inference """
    logging.debug("seeding role-inference %s" % role_inference)

    # todo: role.domainId ? just for global roles?

    role_inference = sanitize(role_inference, ('prior_role', 'implied_role'))

    # resolve role-id's
    prior_role_id = get_role_id(role_inference['prior_role'], keystone)
    if not prior_role_id:
        logging.warn(
            "skipping role-inference '%s', since its prior_role is unknown" % role_inference)
        return
    implied_role_id = get_role_id(role_inference['implied_role'], keystone)
    if not implied_role_id:
        logging.warn(
            "skipping role-inference '%s', since its implied_role is unknown" % role_inference)
        return

    try:
        keystone.inference_rules.get(prior_role_id, implied_role_id)
    except exceptions.NotFound:
        logging.info("create role-inference '%s'" % role_inference)
        keystone.inference_rules.create(prior_role_id, implied_role_id)


def seed_region(region, keystone):
    """ seed a keystone region """
    logging.debug("seeding region %s" % region)

    region = sanitize(region,
                      ('id', 'description', 'parent_region'))
    if 'id' not in region or not region['id']:
        logging.warn(
            "skipping region '%s', since it is misconfigured" % region)
        return

    try:
        result = keystone.regions.get(region['id'])
    except exceptions.NotFound:
        result = None

    if not result:
        logging.info("create region '%s'" % region['id'])
        keystone.regions.create(**region)
    else:  # wtf: why can't they deal with parent_region(_id) consistently
        wtf = region.copy()
        if 'parent_region' in wtf:
            wtf['parent_region_id'] = wtf.pop('parent_region')
        for attr in list(wtf.keys()):
            if wtf[attr] != result._info.get(attr, ''):
                logging.info(
                    "%s differs. update region '%s'" % (attr, region))
                keystone.regions.update(result.id, **region)
                break


def seed_endpoints(service, endpoints, keystone):
    """ seed a keystone service endpoints """
    logging.debug("seeding endpoints %s %s" % (service.name, endpoints))

    for endpoint in endpoints:
        endpoint = sanitize(endpoint, (
            'interface', 'region', 'url', 'enabled', 'name'))
        if 'interface' not in endpoint or not endpoint['interface']:
            logging.warn(
                "skipping endpoint '%s/%s', since it is misconfigured" % (
                    service['name'], endpoint))
            continue

        if 'url' not in endpoint or not endpoint['url']:
            logging.warn(
                "skipping endpoint '%s/%s', since it has no URL configured" % (
                    service.name, endpoint['interface']))
            continue
        try:
            from urllib.parse import urlparse
            parsed = urlparse(endpoint['url'])
            if not parsed.scheme or not parsed.netloc:
                logging.warn(
                    "skipping endpoint '%s/%s', since its URL is misconfigured" % (
                        service.name, endpoint['interface']))
                continue
        except Exception:
            logging.warn(
                "skipping endpoint '%s/%s', since its URL is misconfigured" % (
                    service.name, endpoint['interface']))
            continue

        region = None
        if 'region' in endpoint:
            region = endpoint['region']
            if not region or not region.strip():
                logging.warn(
                    "skipping endpoint '%s/%s', since its region is misconfigured" % (
                        service.name, endpoint['interface']))
                continue

        result = keystone.endpoints.list(service=service.id,
                                         interface=endpoint[
                                             'interface'],
                                         region_id=region)
        if not result:
            logging.info("create endpoint '%s/%s'" % (
                service.name, endpoint['interface']))
            keystone.endpoints.create(service.id, **endpoint)
        else:
            resource = result[0]
            for attr in list(endpoint.keys()):
                if endpoint[attr] != resource._info.get(attr, ''):
                    logging.info("%s differs. update endpoint '%s/%s'" %
                                 (attr, service.name,
                                  endpoint['interface']))
                    keystone.endpoints.update(resource.id, **endpoint)
                    break


def seed_service(service, keystone):
    """ seed a keystone service """
    logging.debug("seeding service %s" % service)
    endpoints = None
    if 'endpoints' in service:
        endpoints = service.pop('endpoints', None)

    service = sanitize(service,
                       ('type', 'name', 'enabled', 'description'))
    if 'name' not in service or not service['name'] \
            or 'type' not in service or not service['type']:
        logging.warn(
            "skipping service '%s', since it is misconfigured" % service)
        return

    result = keystone.services.list(name=service['name'],
                                    type=service['type'])
    if not result:
        logging.info(
            "create service '%s/%s'" % (
                service['name'], service['type']))
        resource = keystone.services.create(**service)
    else:
        resource = result[0]
        for attr in list(service.keys()):
            if service[attr] != resource._info.get(attr, ''):
                logging.info("%s differs. update service '%s/%s'" % (
                    attr, service['name'], service['type']))
                keystone.services.update(resource.id, **service)
                break

    if endpoints:
        seed_endpoints(resource, endpoints, keystone)


def _handle_user_delete(user_list, domain, keystone):
    """Ensure that the user is deleted"""
    if not user_list:
        return

    resource = user_list[0]
    logging.info("delete user '%s/%s' (%s)",
                 domain.name, resource.name, resource.id)
    keystone.users.delete(user=resource)

    if resource.name in _state.user_cache.get(domain.name, {}):
        del _state.user_cache[domain.name][resource.name]


def _handle_user_create_update(user_list, domain, user, keystone):
    """Ensure that the user exists and is up-to-date.

    Password is updated whenever one is present in the seed spec.
    """
    if not user_list:
        logging.info(
            "create user '%s/%s'" % (domain.name, user['name']))
        resource = keystone.users.create(domain=domain, **user)
    else:
        resource = user_list[0]
        non_pw_attrs = {k: v for k, v in user.items() if k != 'password'}
        needs_update = any(
            user[attr] != resource._info.get(attr, '')
            for attr in non_pw_attrs
        )
        if needs_update:
            logging.info(
                "update user '%s/%s'" % (domain.name, user['name']))
            keystone.users.update(resource.id, **non_pw_attrs)
        if 'password' in user:
            logging.info(
                "update password for user '%s/%s'" % (domain.name, user['name']))
            keystone.users.update(resource.id, password=user['password'])

    # cache the user id
    if domain.name not in _state.user_cache:
        _state.user_cache[domain.name] = dict()
    _state.user_cache[domain.name][resource.name] = resource.id


def seed_user(domain, user, keystone):
    """Seed a user to Keystone"""
    should_be_deleted = user.pop('deleted', None)

    user = sanitize(user, (
        'name', 'email', 'description', 'password', 'enabled',
        'default_project'))

    if 'name' not in user or not user['name']:
        logging.warn(
            "skipping user '%s/%s', since it is misconfigured" % (
                domain.name, redact(user)))
        return

    user_list = keystone.users.list(domain=domain.id,
                                 name=user['name'])
    if should_be_deleted:
        _handle_user_delete(user_list, domain, keystone)
    else:
        _handle_user_create_update(user_list, domain, user, keystone)


def seed_role_assignment(domain, ra, keystone, username=None):
    """seed keystone role-assignments"""
    for role in ra:
        assignment = dict()
        assignment['role'] = role['role']
        assignment['user'] = '%s@%s' % (
            username, domain.name)
        if 'system' in role:
            assignment['system'] = role['system']
        else:
            if 'project' in role:
                if '@' in role['project']:
                    assignment['project'] = role['project']
                else:
                    assignment['project'] = '%s@%s' % (
                        role['project'], domain.name)
            elif 'project_id' in role:
                assignment['project_id'] = role['project_id']
            elif 'domain' in role:
                assignment['domain'] = role['domain']
            if 'inherited' in role:
                assignment['inherited'] = role['inherited']

        _state.role_assignments.append(assignment)


def seed_users(domain, users, keystone):
    """ seed keystone users and their role-assignments """
    logging.debug("seeding users %s %s" % (domain.name, users))

    for user in users:
        ra = user.pop('role_assignments', None)
        if user.get('deleted'):
            # No need to fail assigning roles for a deleted user
            ra = None

        if '@' not in user['name']:
            seed_user(domain, user, keystone)

        # add the users role assignments to the list to be resolved later on
        if ra:
            seed_role_assignment(domain, ra, keystone, username=user['name'])


def seed_groups(domain, groups, keystone):
    """ seed keystone groups """
    logging.debug("seeding groups %s %s" % (domain.name, groups))

    for group in groups:
        users = None
        if 'users' in group:
            users = group.pop('users')
        ra = None
        if 'role_assignments' in group:
            ra = group.pop('role_assignments')

        group = sanitize(group, ('name', 'description'))

        if 'name' not in group or not group['name']:
            logging.warn(
                "skipping group '%s/%s', since it is misconfigured" %
                (domain.name, group))
            continue

        result = keystone.groups.list(domain=domain.id,
                                      name=group['name'])
        if not result:
            try:
                logging.info(
                    "create group '%s/%s'" % (domain.name, group['name']))
                resource = keystone.groups.create(domain=domain, **group)
            except exceptions.Forbidden:
                logging.warning(
                    "not authorized to create group '%s/%s', skipping (AD-managed?)" % (
                        domain.name, group['name']))
                continue
        else:
            resource = result[0]
            for attr in list(group.keys()):
                if group[attr] != resource._info.get(attr, ''):
                    logging.info(
                        "%s differs. update group '%s/%s'" % (
                            attr, domain.name, group['name']))
                    try:
                        keystone.groups.update(resource.id, **group)
                    except exceptions.Forbidden:
                        logging.warning(
                            "not authorized to update group '%s/%s', skipping (AD-managed?)" % (
                                domain.name, group['name']))
                    break

        # cache the group id
        if domain.name not in _state.group_cache:
            _state.group_cache[domain.name] = {}
        _state.group_cache[domain.name][resource.name] = resource.id

        if users:
            for user in users:
                if resource.id not in _state.group_members:
                    _state.group_members[resource.id] = []
                if '@' in user:
                    _state.group_members[resource.id].append(user)
                else:
                    _state.group_members[resource.id].append(
                        '%s@%s' % (user, domain.name))

        # add the groups role assignments to the list to be resolved later on
        if ra:
            for role in ra:
                assignment = dict()
                assignment['role'] = role['role']
                assignment['group'] = '%s@%s' % (group['name'], domain.name)
                if 'system' in role:
                    assignment['system'] = role['system']
                else:
                    if 'project' in role:
                        if '@' in role['project']:
                            assignment['project'] = role['project']
                        else:
                            assignment['project'] = '%s@%s' % (
                                role['project'], domain.name)
                    elif 'project_id' in role:
                        assignment['project_id'] = role['project_id']
                    elif 'domain' in role:
                        assignment['domain'] = role['domain']
                    if 'inherited' in role:
                        assignment['inherited'] = role['inherited']
                _state.role_assignments.append(assignment)


def seed_domain_config(domain, driver, keystone):
    logging.debug(
        "seeding domain config %s %s" % (domain.name, redact(driver)))

    # get the current domain configuration
    try:
        result = keystone.domain_configs.get(domain)
        if not domain_config_equal(driver, result.to_dict()):
            logging.info('updating domain config %s' % domain.name)
            keystone.domain_configs.update(domain, driver)
    except exceptions.NotFound:
        logging.info('creating domain config %s' % domain.name)
        keystone.domain_configs.create(domain, driver)
    except Exception as e:
        logging.error(
            'could not configure domain %s: %s' % (domain.name, e))


def domain_config_equal(new, current):
    """
    compares domain configurations (and ignores passwords in the comparison)
    """
    for key, value in list(new.items()):
        if key in current:
            if isinstance(value, dict):
                if not domain_config_equal(value, current[key]):
                    return False
            elif new[key] != current[key]:
                return False
        elif 'password' in key:
            continue  # ignore, since it is supressed during config get
        else:
            return False
    return True


def seed_domain(domain, args, sess):
    logging.debug("seeding domain %s" % domain)

    # grab a keystone client
    keystone = keystoneclient.Client(session=sess,
                                     interface=args.interface)

    users = None
    if 'users' in domain:
        users = domain.pop('users', None)
    groups = None
    if 'groups' in domain:
        groups = domain.pop('groups', None)
    projects = None
    if 'projects' in domain:
        projects = domain.pop('projects', None)
    driver = None
    if 'config' in domain:
        driver = domain.pop('config', None)
    roles = None
    if 'roles' in domain:
        roles = domain.pop('roles', None)
    ra = None
    if 'role_assignments' in domain:
        ra = domain.pop('role_assignments', None)

    domain = sanitize(domain, ('name', 'description', 'enabled'))

    if 'name' not in domain or not domain['name']:
        logging.warn(
            "skipping domain '%s', since it is misconfigured" % domain)
        return

    result = keystone.domains.list(name=domain['name'])
    if not result:
        logging.info("create domain '%s'" % domain['name'])
        resource = keystone.domains.create(**domain)
    else:
        resource = result[0]
        for attr in list(domain.keys()):
            if domain[attr] != resource._info.get(attr, ''):
                logging.info(
                    "%s differs. update domain '%s'" % (
                        attr, domain['name']))
                keystone.domains.update(resource.id, **domain)
                break

    # cache the domain id
    if resource.name not in _state.domain_cache:
        _state.domain_cache[resource.name] = resource.id

    if driver:
        seed_domain_config(resource, driver, keystone)
    if projects:
        from openstack_seeder.neutron import seed_projects
        seed_projects(resource, projects, args, sess)
    if users:
        seed_users(resource, users, keystone)
    if groups:
        seed_groups(resource, groups, keystone)
    if roles:
        for role in roles:
            role['domainId'] = resource.id
            seed_role(role, keystone)
    if ra:
        for role in ra:
            assignment = dict()
            assignment['role'] = role['role']
            assignment['domain'] = domain['name']
            if 'user' in role:
                if '@' in role['user']:
                    assignment['user'] = role['user']
                else:
                    assignment['user'] = '%s@%s' % (
                        role['user'], domain['name'])
            elif 'group' in role:
                if '@' in role['group']:
                    assignment['group'] = role['group']
                else:
                    assignment['group'] = '%s@%s' % (
                        role['group'], domain['name'])
            if 'inherited' in role:
                assignment['inherited'] = role['inherited']
            _state.role_assignments.append(assignment)


def resolve_group_members(keystone):
    for group, users in _state.group_members.items():
        logging.debug("resolving group members %s %s" % (group, users))
        for uid in users:
            username, domain = uid.split('@')
            user = get_user_id(domain, username, keystone)

            if user:
                try:
                    keystone.users.check_in_group(user, group)
                except exceptions.NotFound:
                    logging.info(
                        "add user '%s' to group '%s'" % (uid, group))
                    keystone.users.add_to_group(user, group)
            else:
                logging.warn(
                    "could not add user '%s' to group '%s'" % (
                        uid, group))


def resolve_role_assignments(keystone):
    for assignment in _state.role_assignments:
        logging.debug("resolving role assignment %s" % assignment)

        try:
            role_assignment = dict()
            role = assignment.pop('role')
            role_id = get_role_id(role, keystone)
            if 'user' in assignment:
                user, domain = assignment['user'].split('@')
                id = get_user_id(domain, user, keystone)
                if not id:
                    logging.warn(
                        "user %s not found, skipping role assignment.." %
                        assignment['user'])
                    continue
                role_assignment['user'] = id
            elif 'group' in assignment:
                group, domain = assignment['group'].split('@')
                id = get_group_id(domain, group, keystone)
                if not id:
                    logging.warn(
                        "group %s not found, skipping role assignment.." %
                        assignment['group'])
                    continue
                role_assignment['group'] = id
            if 'system' in assignment:
                role_assignment['system'] = assignment['system']
            else:
                if 'domain' in assignment:
                    id = get_domain_id(assignment['domain'], keystone)
                    if not id:
                        logging.warn(
                            "domain %s not found, skipping role assignment.." %
                            assignment['domain'])
                        continue
                    role_assignment['domain'] = id
                if 'project' in assignment:
                    project, domain = assignment['project'].split('@')
                    id = get_project_id(domain, project, keystone)
                    if not id:
                        logging.warn(
                            "project %s not found, skipping role assignment.." %
                            assignment['project'])
                        continue
                    role_assignment['project'] = id
                elif 'project_id' in assignment:
                    role_assignment['project'] = assignment['project_id']

                if 'inherited' in assignment:
                    role_assignment['os_inherit_extension_inherited'] = \
                        assignment['inherited']

            try:
                keystone.roles.check(role_id, **role_assignment)
            except exceptions.NotFound:
                logging.info("grant '%s' to '%s'" % (role, assignment))
                keystone.roles.grant(role_id, **role_assignment)
        except ValueError as e:
            logging.error(
                "skipped role assignment %s since it is invalid: %s" % (
                    assignment, e))
