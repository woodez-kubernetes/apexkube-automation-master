from django import forms
from django.contrib import admin

from .models import Credential, Inventory, Job, Project


class CredentialAdminForm(forms.ModelForm):
    secret = forms.CharField(widget=forms.Textarea(attrs={"rows": 6}), required=False,
                              help_text="Leave blank to keep existing value.")

    class Meta:
        model = Credential
        fields = ["name", "kind", "secret"]

    def save(self, commit=True):
        instance = super().save(commit=False)
        if not self.cleaned_data.get("secret") and instance.pk:
            instance.secret = Credential.objects.get(pk=instance.pk).secret
        if commit:
            instance.save()
        return instance


@admin.register(Credential)
class CredentialAdmin(admin.ModelAdmin):
    form = CredentialAdminForm
    list_display = ("name", "kind")
    list_filter = ("kind",)
    search_fields = ("name",)

    def get_form(self, request, obj=None, **kwargs):
        form = super().get_form(request, obj, **kwargs)
        if obj is not None:
            form.base_fields["secret"].widget = forms.Textarea(
                attrs={"rows": 6, "placeholder": "(hidden — leave blank to keep)"}
            )
            form.base_fields["secret"].initial = ""
        return form


@admin.register(Project)
class ProjectAdmin(admin.ModelAdmin):
    list_display = ("name", "git_url", "git_branch", "playbook_dir")
    search_fields = ("name", "git_url")


class InventoryAdminForm(forms.ModelForm):
    content = forms.CharField(widget=forms.Textarea(attrs={"rows": 10}), required=False)

    class Meta:
        model = Inventory
        fields = ["name", "source_type", "content", "project"]

    def save(self, commit=True):
        instance = super().save(commit=False)
        if not self.cleaned_data.get("content") and instance.pk:
            instance.content = Inventory.objects.get(pk=instance.pk).content
        if commit:
            instance.save()
        return instance


@admin.register(Inventory)
class InventoryAdmin(admin.ModelAdmin):
    form = InventoryAdminForm
    list_display = ("name", "source_type", "project")
    list_filter = ("source_type",)

    def get_form(self, request, obj=None, **kwargs):
        form = super().get_form(request, obj, **kwargs)
        if obj is not None and obj.source_type == Inventory.SourceType.STATIC:
            form.base_fields["content"].widget = forms.Textarea(
                attrs={"rows": 10, "placeholder": "(hidden — leave blank to keep)"}
            )
            form.base_fields["content"].initial = ""
        return form


@admin.register(Job)
class JobAdmin(admin.ModelAdmin):
    list_display = ("id", "project", "playbook", "status", "return_code", "triggered_via", "started_at", "finished_at")
    list_filter = ("status", "project", "triggered_via")
    search_fields = ("playbook", "git_sha")
    readonly_fields = ("status", "started_at", "finished_at", "return_code", "stdout", "git_sha", "created_at",
                       "cancel_requested")
