from rest_framework import serializers
from vendors.models import DocumentType


class DocumentTypeSerializer(serializers.ModelSerializer):
    class Meta:
        model = DocumentType
        fields = ["id", "name", "description"]

    def validate_name(self, value):
        value = value.strip()
        if not value:
            raise serializers.ValidationError("Document name cannot be empty")
        if DocumentType.objects.filter(organization__isnull=True, name__iexact=value).exists():
            raise serializers.ValidationError("Document type with this name already exists")
        return value
