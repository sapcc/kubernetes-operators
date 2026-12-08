import argparse
from collections import defaultdict
import copy
from functools import lru_cache
import logging
import os
import re
from urllib.parse import urlparse

import requests
import sys
import yaml
from designateclient.v2 import client as designateclient
from keystoneauth1 import session
from keystoneauth1.loading import cli
from keystoneauth1 import exceptions as keystoneauthexceptions
from keystoneclient import exceptions
from keystoneclient.v3 import client as keystoneclient
from neutronclient.v2_0 import client as neutronclient
from novaclient import client as novaclient
from novaclient import exceptions as novaexceptions
from manilaclient.v2 import client as manilaclient
from manilaclient import api_versions
from cinderclient.v3 import client as cinderclient
from osc_placement.http import SessionClient as placementclient
from osc_placement.resources.resource_class import PER_CLASS_URL
from raven.base import Client
from raven.conf import setup_logging
from raven.handlers.logging import SentryHandler
from raven.transport.requests import RequestsHTTPTransport
from swiftclient import client as swiftclient
from urllib3.exceptions import InsecureRequestWarning

# caches
role_cache = {}
domain_cache = {}
project_cache = {}
user_cache = {}
group_cache = {}
subnetpool_cache = {}
network_cache = {}
subnet_cache = {}

# assignments to be resolved after everything else has been processed
group_members = {}
role_assignments = []


def get_role_id(name, keystone):
    """ get a (cached) role-id for a role name """
    result = None
    if name not in role_cache:
        roles = keystone.roles.list(name=name)
        if roles:
            result = role_cache[name] = roles[0].id
    else:
        result = role_cache[name]
    if not result:
        logging.error("role %s not found" % name)
    return result


def get_domain_id(name, keystone):
    """ get a (cached) domain-id for a domain name """
    result = None
    if name not in domain_cache:
        domains = keystone.domains.list(name=name)
        if domains:
            result = domain_cache[name] = domains[0].id
    else:
        result = domain_cache[name]
    if not result:
        logging.error("domain %s not found" % name)
    return result


def get_project_id(domain, name, keystone):
    """ get a (cached) project-id for a domain and project name """
    result = None
    if domain not in project_cache:
        project_cache[domain] = dict()
    if name not in project_cache[domain]:
        projects = keystone.projects.list(
            domain=get_domain_id(domain, keystone),
            name=name)
        if projects:
            result = project_cache[domain][name] = projects[0].id
    else:
        result = project_cache[domain][name]
    if not result:
        logging.error("project %s/%s not found" % (domain, name))
    return result


def get_user_id(domain, name, keystone):
    """ get a (cached) user-id for a domain and user name """
    result = None
    if domain not in user_cache:
        user_cache[domain] = dict()
    if name not in user_cache[domain]:
        users = keystone.users.list(
            domain=get_domain_id(domain, keystone),
            name=name)
        if users:
            result = user_cache[domain][name] = users[0].id
    else:
        result = user_cache[domain][name]
    if not result:
        logging.error("user %s/%s not found" % (domain, name))
    return result


def get_group_id(domain, name, keystone):
    """ get a (cached) group-id for a domain and group name """
    result = None
    if domain not in group_cache:
        group_cache[domain] = dict()
    if name not in group_cache[domain]:
        groups = keystone.groups.list(
            domain=get_domain_id(domain, keystone),
            name=name)
        if groups:
            result = group_cache[domain][name] = groups[0].id
    else:
        result = group_cache[domain][name]
    if not result:
        logging.error("group %s/%s not found" % (domain, name))
    return result


def get_subnetpool_id(project_id, name, neutron):
    """ get a (cached) subnetpool-id for a project-id and subnetpool name """
    if project_id not in subnetpool_cache:
        subnetpool_cache[project_id] = dict()
    if name not in subnetpool_cache[project_id]:
        query = {'tenant_id': project_id, 'name': name}
        result = neutron.list_subnetpools(retrieve_all=True, **query)
        if result and result['subnetpools']:
            result = subnetpool_cache[project_id][name] = \
                result['subnetpools'][0]['id']
        else:
            result = None
    else:
        result = subnetpool_cache[project_id][name]
    if not result:
        logging.error("subnetpool %s/%s not found" % (project_id, name))
    return result


def get_network_id(project_id, name, neutron):
    """ get a (cached) network-id for a project-id and network name """
    if project_id not in network_cache:
        network_cache[project_id] = dict()
    if name not in network_cache[project_id]:
        query = {'tenant_id': project_id, 'name': name}
        result = neutron.list_networks(retrieve_all=True, **query)
        if result and result['networks']:
            result = network_cache[project_id][name] = \
                result['networks'][0]['id']
        else:
            result = None
    else:
        result = network_cache[project_id][name]
    if not result:
        logging.error("network %s/%s not found" % (project_id, name))
    return result


def get_subnet_id(project_id, name, neutron):
    """ get a (cached) subnet-id for a project-id and subnet name """
    if project_id not in subnet_cache:
        subnet_cache[project_id] = dict()
    if name not in subnet_cache[project_id]:
        query = {'tenant_id': project_id, 'name': name}
        result = neutron.list_subnets(retrieve_all=True, **query)
        if result and result['subnets']:
            result = subnet_cache[project_id][name] = \
                result['subnets'][0]['id']
        else:
            result = None
    else:
        result = subnet_cache[project_id][name]
    if not result:
        logging.error("subnet %s/%s not found" % (project_id, name))
    return result


def sanitize(source, keys):
    result = {}
    for attr in keys:
        if attr in source:
            if isinstance(source[attr], str):
                result[attr] = source[attr].strip()
            else:
                result[attr] = source[attr]
    return result


def redact(source,
           keys=('password', 'secret', 'userPassword', 'cam_password')):
    def _blankout(data, k):
        if isinstance(data, list):
            for item in data:
                _blankout(item, k)
        elif isinstance(data, dict):
            for attr in keys:
                if attr in data:
                    if isinstance(data[attr], str):
                        data[attr] = '********'
            for k, v in data.items():
                _blankout(v, keys)

    result = copy.deepcopy(source)
    _blankout(result, keys)
    return result


def _reset_caches():
    """Reset the module-level ID caches before each seed request."""
    global role_cache, domain_cache, project_cache, user_cache
    global group_cache, subnetpool_cache, network_cache, subnet_cache
    role_cache = {}
    domain_cache = {}
    project_cache = {}
    user_cache = {}
    group_cache = {}
    subnetpool_cache = {}
    network_cache = {}
    subnet_cache = {}
