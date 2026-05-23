from rest_framework import serializers

from core.models import Credential, Inventory, Job, Project


class CredentialSerializer(serializers.ModelSerializer):
    secret = serializers.CharField(write_only=True, required=False, allow_blank=True)

    class Meta:
        model = Credential
        fields = ["id", "name", "kind", "secret"]

    def update(self, instance, validated_data):
        if not validated_data.get("secret"):
            validated_data.pop("secret", None)
        return super().update(instance, validated_data)


class ProjectSerializer(serializers.ModelSerializer):
    class Meta:
        model = Project
        fields = ["id", "name", "git_url", "git_branch", "playbook_dir", "scm_credential"]


class InventorySerializer(serializers.ModelSerializer):
    content = serializers.CharField(write_only=True, required=False, allow_blank=True)

    class Meta:
        model = Inventory
        fields = ["id", "name", "source_type", "content", "project"]

    def update(self, instance, validated_data):
        if not validated_data.get("content"):
            validated_data.pop("content", None)
        return super().update(instance, validated_data)


class JobSerializer(serializers.ModelSerializer):
    project_name = serializers.CharField(source="project.name", read_only=True)
    inventory_name = serializers.CharField(source="inventory.name", read_only=True)
    triggered_by_username = serializers.CharField(source="triggered_by.username", read_only=True, default=None)

    class Meta:
        model = Job
        fields = [
            "id", "project", "project_name", "playbook", "inventory", "inventory_name",
            "status", "extra_vars", "triggered_by_username", "triggered_via",
            "started_at", "finished_at", "return_code", "git_sha", "created_at",
        ]
        read_only_fields = fields


class LaunchSerializer(serializers.Serializer):
    playbook = serializers.CharField()
    inventory_id = serializers.IntegerField()
    credential_ids = serializers.ListField(child=serializers.IntegerField(), required=False, default=list)
    extra_vars = serializers.DictField(required=False, default=dict)
