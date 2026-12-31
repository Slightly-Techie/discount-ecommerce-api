import mimetypes

from django.db import transaction
from django.db.models import ProtectedError
from django.http import FileResponse, Http404
from django.utils import timezone
from rest_framework import generics, permissions, status
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from api.common.permissions import (
    IsAdminOrManager,
    IsApprovedVendorAdmin,
    IsPlatformAdmin,
)
from api.notifications.services import (
    notify_payment_reviewed,
    notify_payment_submitted,
    notify_vendor_payment_accounts_changed,
)
from api.orders.models import Order

from .models import PaymentAccount, PaymentSubmission
from .serializers import (
    AdminPaymentAccountSerializer,
    AdminPaymentSubmissionSerializer,
    PaymentAccountSerializer,
    PaymentSubmissionCreateSerializer,
    PaymentSubmissionSerializer,
)


class PublicPaymentAccountListView(generics.ListAPIView):
    """GrottoMore's own active accounts (unpaginated).

    Sellers' accounts are not listed here: shoppers see them on the seller's
    product pages (ProductVendorSerializer) and on their own pending orders
    (OrderSerializer.payment_accounts).
    """

    permission_classes = [permissions.AllowAny]
    serializer_class = PaymentAccountSerializer
    pagination_class = None
    queryset = PaymentAccount.objects.filter(is_active=True, vendor__isnull=True)


class _AccountChangeNoticeMixin:
    """Emails a seller's owners whenever one of their accounts changes."""

    def _notice(self, account, action):
        if account.vendor_id:
            notify_vendor_payment_accounts_changed(
                account.vendor, account, action, self.request.user
            )

    def perform_update(self, serializer):
        old_vendor = serializer.instance.vendor
        account = serializer.save()
        self._notice(account, "changed")
        if old_vendor is not None and old_vendor.pk != account.vendor_id:
            notify_vendor_payment_accounts_changed(
                old_vendor, account, "moved away from your store", self.request.user
            )

    def destroy(self, request, *args, **kwargs):
        account = self.get_object()
        try:
            response = super().destroy(request, *args, **kwargs)
        except ProtectedError:
            return Response(
                {
                    "detail": "Shoppers have already paid into this account. Hide it instead of deleting it."
                },
                status=status.HTTP_409_CONFLICT,
            )
        self._notice(account, "removed")
        return response


class AdminPaymentAccountListCreateView(
    _AccountChangeNoticeMixin, generics.ListCreateAPIView
):
    """All accounts. Filter GrottoMore's own with ?vendor__isnull=true or a seller's with ?vendor=<id>."""

    permission_classes = [permissions.IsAuthenticated, IsPlatformAdmin]
    serializer_class = AdminPaymentAccountSerializer
    queryset = PaymentAccount.objects.select_related("vendor")
    search_fields = ["provider", "account_name", "account_number"]
    filterset_fields = {"vendor": ["exact", "isnull"]}

    def perform_create(self, serializer):
        self._notice(serializer.save(), "added")


class AdminPaymentAccountDetailView(
    _AccountChangeNoticeMixin, generics.RetrieveUpdateDestroyAPIView
):
    permission_classes = [permissions.IsAuthenticated, IsPlatformAdmin]
    serializer_class = AdminPaymentAccountSerializer
    queryset = PaymentAccount.objects.select_related("vendor")


class VendorPaymentAccountListCreateView(
    _AccountChangeNoticeMixin, generics.ListCreateAPIView
):
    """A seller's own accounts, which shoppers pay them into directly."""

    permission_classes = [permissions.IsAuthenticated, IsApprovedVendorAdmin]
    serializer_class = PaymentAccountSerializer
    search_fields = ["provider", "account_name", "account_number"]

    def get_queryset(self):
        return PaymentAccount.objects.filter(vendor_id=self.request.user.vendor_id)

    def perform_create(self, serializer):
        self._notice(serializer.save(vendor=self.request.user.vendor), "added")


class VendorPaymentAccountDetailView(
    _AccountChangeNoticeMixin, generics.RetrieveUpdateDestroyAPIView
):
    permission_classes = [permissions.IsAuthenticated, IsApprovedVendorAdmin]
    serializer_class = PaymentAccountSerializer

    def get_queryset(self):
        return PaymentAccount.objects.filter(vendor_id=self.request.user.vendor_id)


class PaymentSubmissionListCreateView(generics.ListCreateAPIView):
    """A shopper's own payment submissions; POST submits proof for pending orders."""

    permission_classes = [permissions.IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    def get_queryset(self):
        return (
            PaymentSubmission.objects.filter(user=self.request.user)
            .select_related("account")
            .prefetch_related("orders")
        )

    def get_serializer_class(self):
        return (
            PaymentSubmissionCreateSerializer
            if self.request.method == "POST"
            else PaymentSubmissionSerializer
        )

    def create(self, request, *args, **kwargs):
        serializer = PaymentSubmissionCreateSerializer(
            data=request.data, context={"request": request}
        )
        serializer.is_valid(raise_exception=True)
        with transaction.atomic():
            submission = serializer.save()
        notify_payment_submitted(submission)
        data = PaymentSubmissionSerializer(
            submission, context={"request": request}
        ).data
        return Response(data, status=status.HTTP_201_CREATED)


class PaymentScreenshotView(APIView):
    """Streams a proof image to its submitter, the seller it was paid to, or admins/managers; 404 for anyone else."""

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, pk):
        submission = (
            PaymentSubmission.objects.select_related("account").filter(pk=pk).first()
        )
        allowed = submission and (
            submission.user_id == request.user.id
            or IsAdminOrManager().has_permission(request, self)
            or (
                submission.account.vendor_id is not None
                and submission.account.vendor_id == getattr(request.user, "vendor_id", None)
                and IsApprovedVendorAdmin().has_permission(request, self)
            )
        )
        if not allowed or not submission.screenshot:
            raise Http404
        content_type = (
            mimetypes.guess_type(submission.screenshot.name)[0]
            or "application/octet-stream"
        )
        response = FileResponse(
            submission.screenshot.open("rb"), content_type=content_type
        )
        response["Cache-Control"] = "private, no-store"
        response["X-Content-Type-Options"] = "nosniff"
        return response


class AdminPaymentSubmissionListView(generics.ListAPIView):
    permission_classes = [permissions.IsAuthenticated, IsAdminOrManager]
    serializer_class = AdminPaymentSubmissionSerializer
    filterset_fields = ["status"]
    search_fields = ["reference", "sender_name", "user__email"]
    queryset = PaymentSubmission.objects.select_related(
        "user", "account"
    ).prefetch_related("orders")


class _ReviewView(APIView):
    """Admins and managers can review any payment (and step in on disputes)."""

    permission_classes = [permissions.IsAuthenticated, IsAdminOrManager]

    def _reviewable(self):
        return PaymentSubmission.objects.all()

    def _locked_submission(self, pk):
        submission = self._reviewable().select_for_update().filter(pk=pk).first()
        if submission is None:
            raise Http404
        return submission

    def _already_reviewed(self):
        return Response(
            {"detail": "This payment has already been reviewed."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    def _done(self, request, submission):
        notify_payment_reviewed(submission)
        return Response(
            AdminPaymentSubmissionSerializer(
                submission, context={"request": request}
            ).data
        )


class ConfirmPaymentView(_ReviewView):
    def post(self, request, pk):
        with transaction.atomic():
            submission = self._locked_submission(pk)
            if submission.status != PaymentSubmission.Status.SUBMITTED:
                return self._already_reviewed()
            orders = list(submission.orders.select_for_update())
            blocked = [o for o in orders if not o.can_transition(Order.Status.PAID)]
            if blocked:
                o = blocked[0]
                return Response(
                    {
                        "detail": f"Order {str(o.id)[:8].upper()} is "
                        f"{o.get_status_display().lower()} and can't be marked paid."
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )
            for order in orders:
                order.set_status(Order.Status.PAID)
            submission.status = PaymentSubmission.Status.CONFIRMED
            submission.reviewed_by = request.user
            submission.reviewed_at = timezone.now()
            submission.save()
        return self._done(request, submission)


class RejectPaymentView(_ReviewView):
    def post(self, request, pk):
        reason = (request.data.get("reason") or "").strip()
        if not reason:
            return Response(
                {"reason": ["Give a reason so the shopper knows what to fix."]},
                status=status.HTTP_400_BAD_REQUEST,
            )
        with transaction.atomic():
            submission = self._locked_submission(pk)
            if submission.status != PaymentSubmission.Status.SUBMITTED:
                return self._already_reviewed()
            submission.status = PaymentSubmission.Status.REJECTED
            submission.rejection_reason = reason
            submission.reviewed_by = request.user
            submission.reviewed_at = timezone.now()
            submission.save()
        return self._done(request, submission)


class _VendorReviewMixin:
    """A seller reviews only the payments made into their own accounts."""

    permission_classes = [permissions.IsAuthenticated, IsApprovedVendorAdmin]

    def _reviewable(self):
        return PaymentSubmission.objects.filter(
            account__vendor_id=self.request.user.vendor_id
        )


class VendorPaymentSubmissionListView(generics.ListAPIView):
    permission_classes = [permissions.IsAuthenticated, IsApprovedVendorAdmin]
    serializer_class = AdminPaymentSubmissionSerializer
    filterset_fields = ["status"]
    search_fields = ["reference", "sender_name", "user__email"]

    def get_queryset(self):
        return (
            PaymentSubmission.objects.filter(
                account__vendor_id=self.request.user.vendor_id
            )
            .select_related("user", "account")
            .prefetch_related("orders")
        )


class VendorConfirmPaymentView(_VendorReviewMixin, ConfirmPaymentView):
    pass


class VendorRejectPaymentView(_VendorReviewMixin, RejectPaymentView):
    pass
