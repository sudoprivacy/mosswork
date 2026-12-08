from django import forms

from .models import Capability


class AgentForm(forms.Form):
    name = forms.CharField(max_length=100)
    description = forms.CharField(max_length=500, required=False)


class DraftForm(AgentForm):
    prompt = forms.CharField(max_length=24000)
    model = forms.CharField(max_length=180)
    capabilities = forms.ModelMultipleChoiceField(
        queryset=Capability.objects.filter(active=True), required=False
    )
