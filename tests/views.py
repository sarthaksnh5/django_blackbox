from django.http import FileResponse, HttpResponse, JsonResponse, StreamingHttpResponse
from rest_framework import serializers, viewsets
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from django_blackbox.exceptions import ServerIncident
from django_blackbox.helpers import create_error_response

from .models import Item

PDF_BYTES = b"%PDF-1.4\n\x00\x01\x02binary\x00content\n%%EOF"


def echo(request):
    return JsonResponse({"ok": True})


def boom(request):
    raise ValueError("plain django view exploded")


def bad_request(request):
    return JsonResponse({"detail": "nope"}, status=400)


def login(request):
    token = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.c2lnbmF0dXJlc2lnbmF0dXJl"
    return JsonResponse({"access": token, "refresh_token": "plain-refresh", "user": {"name": "a"}})


def pdf_download(request):
    response = HttpResponse(PDF_BYTES, content_type="application/pdf")
    response["Content-Disposition"] = 'attachment; filename="report.pdf"'
    return response


def stream_download(request):
    response = StreamingHttpResponse(iter([b"a,b\n", b"1,2\n"]), content_type="text/csv")
    response["Content-Disposition"] = 'attachment; filename="data.csv"'
    return response


class DrfBoom(APIView):
    authentication_classes = []
    permission_classes = []

    def get(self, request):
        raise RuntimeError("drf view exploded")


class DrfServerIncident(APIView):
    authentication_classes = []
    permission_classes = []

    def get(self, request):
        raise ServerIncident("Report generation failed.")


class DrfHelperError(APIView):
    authentication_classes = []
    permission_classes = []

    def get(self, request):
        try:
            raise KeyError("missing")
        except KeyError as exc:
            return create_error_response("Report generation failed.", exc)


class Upload(APIView):
    authentication_classes = []
    permission_classes = []
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    def post(self, request):
        files = request.FILES.getlist("file")
        return Response({"received": [f.name for f in files], "fields": sorted(request.data.keys())})


class UploadNoStore(Upload):
    blackbox_store_documents = False


class ItemSerializer(serializers.ModelSerializer):
    class Meta:
        model = Item
        fields = ["id", "name", "description", "api_token", "password"]


class ItemViewSet(viewsets.ModelViewSet):
    authentication_classes = []
    permission_classes = []
    queryset = Item.objects.all()
    serializer_class = ItemSerializer
