"""
The IAM roles of the registry's ECS hosts, and what they let a host do to ECS clusters that aren't the registry's.
"""

from typing import Any, Dict, List, Set

from boto3 import Session

# What terraform-aws-ecs 7.0.0 and later attach to the hosts' role instead of ecs:* on every resource.
ECS_INSTANCE_POLICY_ARN = (
    "arn:aws:iam::aws:policy/service-role/AmazonEC2ContainerServiceforEC2Role"
)

# A cluster and a service that aren't the registry's. IAM's policy simulator needs no real resource.
OTHER_CLUSTER = "not-the-registry"
OTHER_SERVICE = "not-the-registry"
OTHER_TASK_ID = "0123456789abcdef0123456789abcdef"

# Read another service's tasks (and the commands in their overrides), stop them, delete the service.
DENIED_ACTIONS = ("ecs:DescribeTasks", "ecs:StopTask", "ecs:DeleteService")

# Actions that, allowed on every resource, give a host every ECS action or every action.
WILDCARD_ACTIONS = frozenset({"*", "ecs:*"})


class HostRoles:
    """
    The roles of the instance profiles the registry's hosts run with: the one in the launch template of their
    Auto Scaling group, and the ones of the hosts in service.

    The Auto Scaling group is found through the ECS cluster's capacity provider, so no Terraform output is needed:
    every release of the registry has the cluster.
    """

    def __init__(self, boto3_session: Session, aws_region: str, cluster: str):
        """
        :param boto3_session: Session in the test account.
        :param aws_region: Region the registry runs in.
        :param cluster: Name of the registry's ECS cluster.
        """
        self._autoscaling = boto3_session.client("autoscaling", region_name=aws_region)
        self._ec2 = boto3_session.client("ec2", region_name=aws_region)
        self._ecs = boto3_session.client("ecs", region_name=aws_region)
        self._iam = boto3_session.client("iam")
        self._aws_region = aws_region
        self._cluster = cluster

    # --- Public methods ---

    def assert_cant_touch_other_clusters(self) -> List[str]:
        """
        Fail unless every role the hosts run with has AWS's ECS instance policy, no ``*`` or ``ecs:*`` on every
        resource, and is denied :data:`DENIED_ACTIONS` on a cluster that isn't the registry's.

        :return: The roles checked.
        """
        role_names = self.role_names()
        assert role_names, "Found no role for the registry's hosts"
        for role_name in role_names:
            attached = self.attached_policy_arns(role_name)
            assert (
                ECS_INSTANCE_POLICY_ARN in attached
            ), f"{role_name} lacks {ECS_INSTANCE_POLICY_ARN}; attached: {attached}"
            grants = self.wildcard_grants(role_name)
            assert (
                not grants
            ), f"{role_name} allows a wildcard on every resource:\n" + "\n".join(grants)
            decisions = self.simulate_on_other_cluster(role_name)
            allowed = {
                action: decision
                for action, decision in decisions.items()
                if decision == "allowed"
            }
            assert (
                not allowed
            ), f"IAM's policy simulator allows {role_name} on cluster {OTHER_CLUSTER}: {allowed}"
        return role_names

    def attached_policy_arns(self, role_name: str) -> List[str]:
        """
        List the managed policies attached to a role.

        :param role_name: The role.
        :return: Policy ARNs.
        """
        return [
            policy["PolicyArn"]
            for page in self._iam.get_paginator("list_attached_role_policies").paginate(
                RoleName=role_name
            )
            for policy in page["AttachedPolicies"]
        ]

    def role_names(self) -> List[str]:
        """
        Find the roles the hosts run with, now and after the next launch.

        :return: Role names, sorted.
        :raise LookupError: If the cluster has no Auto Scaling group, or a profile has no role.
        """
        asg = self._auto_scaling_group()
        profiles = {self._launch_template_profile(asg)}
        instance_ids = [
            instance["InstanceId"]
            for instance in asg["Instances"]
            if instance["LifecycleState"] == "InService"
        ]
        if instance_ids:
            for reservation in self._ec2.describe_instances(InstanceIds=instance_ids)[
                "Reservations"
            ]:
                for instance in reservation["Instances"]:
                    profiles.add(
                        self._profile_name(instance["IamInstanceProfile"]["Arn"])
                    )
        roles: Set[str] = set()
        for profile in profiles:
            profile_roles = self._iam.get_instance_profile(InstanceProfileName=profile)[
                "InstanceProfile"
            ]["Roles"]
            if not profile_roles:
                raise LookupError(f"Instance profile {profile} has no role")
            roles.update(role["RoleName"] for role in profile_roles)
        return sorted(roles)

    def simulate_on_other_cluster(self, role_name: str) -> Dict[str, str]:
        """
        Ask IAM's policy simulator whether a role may take :data:`DENIED_ACTIONS` on a cluster that isn't the
        registry's.

        :param role_name: The role.
        :return: Map of action to the simulator's decision: ``allowed``, ``explicitDeny`` or ``implicitDeny``.
        """
        role_arn = self._iam.get_role(RoleName=role_name)["Role"]["Arn"]
        account_id = role_arn.split(":")[4]
        prefix = f"arn:aws:ecs:{self._aws_region}:{account_id}"
        task_arn = f"{prefix}:task/{OTHER_CLUSTER}/{OTHER_TASK_ID}"
        resources = {
            "ecs:DescribeTasks": task_arn,
            "ecs:StopTask": task_arn,
            "ecs:DeleteService": f"{prefix}:service/{OTHER_CLUSTER}/{OTHER_SERVICE}",
        }
        cluster_arn = f"{prefix}:cluster/{OTHER_CLUSTER}"
        decisions = {}
        for action in DENIED_ACTIONS:
            results = self._iam.simulate_principal_policy(
                PolicySourceArn=role_arn,
                ActionNames=[action],
                ResourceArns=[resources[action]],
                ContextEntries=[
                    {
                        "ContextKeyName": "ecs:cluster",
                        "ContextKeyValues": [cluster_arn],
                        "ContextKeyType": "string",
                    }
                ],
            )["EvaluationResults"]
            decisions[action] = results[0]["EvalDecision"]
        return decisions

    def wildcard_grants(self, role_name: str) -> List[str]:
        """
        Find the statements in a role's policies that allow ``*`` or ``ecs:*``, or every action but some, on every
        resource.

        :param role_name: The role.
        :return: One description per statement found: the policy and the statement.
        """
        found = []
        for policy, document in self._policy_documents(role_name).items():
            for statement in self._as_list(document.get("Statement")):
                if statement.get("Effect") != "Allow":
                    continue
                if "*" not in self._as_list(statement.get("Resource")):
                    continue
                actions = {
                    action.lower() for action in self._as_list(statement.get("Action"))
                }
                if actions & WILDCARD_ACTIONS or "NotAction" in statement:
                    found.append(f"{policy}: {statement}")
        return found

    # --- Private methods ---

    def _auto_scaling_group(self) -> Dict[str, Any]:
        """
        Find the Auto Scaling group behind the cluster's capacity provider.

        :return: The group, as ``describe_auto_scaling_groups`` returns it.
        :raise LookupError: If the cluster has no capacity provider with an Auto Scaling group.
        """
        clusters = self._ecs.describe_clusters(clusters=[self._cluster])["clusters"]
        names = clusters[0]["capacityProviders"] if clusters else []
        providers = (
            self._ecs.describe_capacity_providers(capacityProviders=names)[
                "capacityProviders"
            ]
            if names
            else []
        )
        asg_arns = [
            provider["autoScalingGroupProvider"]["autoScalingGroupArn"]
            for provider in providers
            if "autoScalingGroupProvider" in provider
        ]
        if not asg_arns:
            raise LookupError(f"ECS cluster {self._cluster} has no Auto Scaling group")
        asg_name = asg_arns[0].split("autoScalingGroupName/")[1]
        return self._autoscaling.describe_auto_scaling_groups(
            AutoScalingGroupNames=[asg_name]
        )["AutoScalingGroups"][0]

    def _launch_template_profile(self, asg: Dict[str, Any]) -> str:
        """
        Find the instance profile in the launch template version the group launches hosts from.

        :param asg: The group, as ``describe_auto_scaling_groups`` returns it.
        :return: The profile's name.
        """
        # website-pod uses a mixed instances policy when on_demand_base_capacity is set, as the registry does.
        policy = asg.get("MixedInstancesPolicy")
        template = (
            policy["LaunchTemplate"]["LaunchTemplateSpecification"]
            if policy
            else asg["LaunchTemplate"]
        )
        data = self._ec2.describe_launch_template_versions(
            LaunchTemplateId=template["LaunchTemplateId"],
            Versions=[template["Version"]],
        )["LaunchTemplateVersions"][0]["LaunchTemplateData"]
        profile = data["IamInstanceProfile"]
        return (
            profile["Name"] if "Name" in profile else self._profile_name(profile["Arn"])
        )

    def _policy_documents(self, role_name: str) -> Dict[str, Dict[str, Any]]:
        """
        Read the documents of every policy of a role: the default version of each attached policy, and each
        inline policy.

        :param role_name: The role.
        :return: Map of policy ARN or inline policy name to its document.
        """
        documents = {}
        for arn in self.attached_policy_arns(role_name):
            version = self._iam.get_policy(PolicyArn=arn)["Policy"]["DefaultVersionId"]
            documents[arn] = self._iam.get_policy_version(
                PolicyArn=arn, VersionId=version
            )["PolicyVersion"]["Document"]
        for page in self._iam.get_paginator("list_role_policies").paginate(
            RoleName=role_name
        ):
            for name in page["PolicyNames"]:
                documents[f"{role_name} inline {name}"] = self._iam.get_role_policy(
                    RoleName=role_name, PolicyName=name
                )["PolicyDocument"]
        return documents

    # --- Private static methods ---

    @staticmethod
    def _as_list(value: Any) -> List[Any]:
        """
        Read a policy element that may be one value or a list of them.

        :param value: For example a statement's ``Action``.
        :return: The values; empty if the element is missing.
        """
        if value is None:
            return []
        if isinstance(value, (list, tuple)):
            return list(value)
        return [value]

    @staticmethod
    def _profile_name(profile_arn: str) -> str:
        """
        :param profile_arn: For example ``arn:aws:iam::<account>:instance-profile/path/name``.
        :return: The profile's name, the last part of its ARN.
        """
        return profile_arn.split("/")[-1]
