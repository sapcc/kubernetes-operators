import logging

from keystoneauth1 import exceptions as keystoneauthexceptions
from keystoneclient.v3 import client as keystoneclient

from openstack_seeder.utils import sanitize, get_project_id, get_user_id


def seed_project_ec2_creds(project, domain, creds, args, sess):
    """
    Seed a projects ec2 credentials
    """

    logging.debug("seeding ec2 credentials of project %s" % project.name)

    try:
        # grab a keystone client
        keystone = keystoneclient.Client(session=sess,
                                         interface=args.interface)
    except Exception as e:
        logging.error("Couldn't get keystone client")
        return

    for cred in creds:
        cred = sanitize(cred, ('user', 'user_domain', 'access', 'key'))
        project_id = get_project_id(domain.name, project.name, keystone)
        user_id = get_user_id(cred['user_domain'], cred['user'], keystone)

        if cred.get('access') is None or cred.get('key') is None:
            logging.error(
                "missing access or key for ec2 credentials"
            )
            return

        try:
            # Check if credential exsist - Update if exists
            keystone.credentials.create(user=user_id, type="ec2", project=project_id,
                                        blob='{"access":"' + cred['access'] +
                                             '", "secret":"' + cred['key'] + '"}')
        except keystoneauthexceptions.http.Conflict as e:
            logging.info("Ec2 credentials already exist")
            return
        except Exception as e:
            logging.error("Could not seed ec2 credentials")
