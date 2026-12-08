import logging

from keystoneclient import exceptions
from swiftclient import client as swiftclient


def seed_swift(project, swift, args, sess):
    """
    Seeds swift account and containers for a project
    """

    if 'enabled' in swift and swift['enabled']:
        logging.debug(
            "seeding swift account for project %s" % project.name)

        try:
            service_token = sess.get_token()

            # poor mans storage-url generation
            try:
                swift_endpoint = sess.get_endpoint(
                    service_type='object-store',
                    interface=args.interface)
            except exceptions.EndpointNotFound:
                swift_endpoint = sess.get_endpoint(
                    service_type='object-store',
                    interface='admin')

            storage_url = swift_endpoint.split('/AUTH_')[
                0] + '/AUTH_' + project.id

            # Create swiftclient Connection
            conn = swiftclient.Connection(session=sess,
                                          preauthurl=storage_url,
                                          preauthtoken=service_token,
                                          insecure=True)
            try:
                # see if the account already exists
                conn.head_account()
            except swiftclient.ClientException:
                # nope, go create it
                logging.info(
                    'creating swift account for project %s' % project.name)
                swiftclient.put_object(storage_url, token=service_token)

            # seed swift containers
            if 'containers' in swift:
                seed_swift_containers(project, swift['containers'],
                                      conn)

        except Exception as e:
            logging.error(
                "could not seed swift account for project %s: %s" % (
                    project.name, e))
            raise


def seed_swift_containers(project, containers, conn):
    """
    Creates swift containers for a project
    """

    logging.debug(
        "seeding swift containers for project %s" % project.name)

    for container in containers:
        try:
            # prepare the container metadata
            headers = {}
            if 'metadata' in container:
                for meta in list(container['metadata'].keys()):
                    header = 'x-container-%s' % meta
                    headers[header] = str(container['metadata'][meta])
            try:
                # see if the container already exists
                result = conn.head_container(container['name'])
                for header in list(headers.keys()):
                    if headers[header] != result.get(header, ''):
                        logging.info(
                            "%s differs. update container %s/%s" % (
                                header, project.name,
                                container['name']))
                        conn.post_container(container['name'], headers)
                        break
            except swiftclient.ClientException:
                # nope, go create it
                logging.info(
                    'creating swift container %s/%s' % (
                        project.name, container['name']))
                conn.put_container(container['name'], headers)
        except Exception as e:
            logging.error(
                "could not seed swift container for project %s: %s" % (
                    project.name, e))
            raise
