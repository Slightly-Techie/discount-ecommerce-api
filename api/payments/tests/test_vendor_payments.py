"""Shoppers pay sellers directly; each seller manages their own accounts and confirms payments."""

from decimal import Decimal

import pytest
from django.core import mail
from django.urls import reverse

from api.notifications.models import Notification
from api.orders.models import Order
from api.payments.models import PaymentAccount, PaymentSubmission

pytestmark = pytest.mark.django_db


@pytest.fixture
def seller(vendor_factory, user_factory):
    vendor = vendor_factory()
    owner = user_factory(role="vendor_admin", vendor=vendor)
    return vendor, owner


@pytest.fixture
def seller_account(seller, payment_account_factory):
    vendor, _ = seller
    return payment_account_factory(vendor=vendor, account_name=vendor.name)


def submit(api_client, account, order, **extra):
    data = {
        "account": str(account.id),
        "order_ids": [str(order.id)],
        "reference": "TX999",
        "sender_name": "Kofi Boateng",
    }
    data.update(extra)
    return api_client.post(reverse("payments:submission-list"), data, format="json")


# Seller-managed accounts


def test_seller_adds_account_and_owner_is_emailed(api_client, seller):
    vendor, owner = seller
    api_client.force_authenticate(user=owner)

    response = api_client.post(
        reverse("payments:vendor-account-list"),
        {
            "kind": "momo",
            "provider": "MTN MoMo",
            "account_name": "Ama's Kitchenware",
            "account_number": "0241234567",
        },
        format="json",
    )

    assert response.status_code == 201, response.data
    account = PaymentAccount.objects.get()
    assert account.vendor == vendor
    assert response.data["vendor"] == vendor.id
    assert len(mail.outbox) == 1
    assert mail.outbox[0].to == [owner.email]
    assert "added" in mail.outbox[0].subject


def test_seller_cannot_assign_account_to_another_vendor(
    api_client, seller, vendor_factory
):
    _, owner = seller
    other = vendor_factory()
    api_client.force_authenticate(user=owner)

    response = api_client.post(
        reverse("payments:vendor-account-list"),
        {
            "vendor": str(other.id),
            "kind": "momo",
            "provider": "MTN MoMo",
            "account_name": "Mine",
            "account_number": "0241234567",
        },
        format="json",
    )

    assert response.status_code == 201
    assert PaymentAccount.objects.get().vendor == owner.vendor


def test_seller_sees_and_edits_only_their_own_accounts(
    api_client, seller, seller_account, payment_account_factory, vendor_factory
):
    _, owner = seller
    theirs = payment_account_factory(vendor=vendor_factory())
    platform = payment_account_factory()
    api_client.force_authenticate(user=owner)

    listed = api_client.get(reverse("payments:vendor-account-list")).data["results"]
    assert [a["id"] for a in listed] == [str(seller_account.id)]

    for other in (theirs, platform):
        url = reverse("payments:vendor-account-detail", args=[other.id])
        assert api_client.patch(url, {"account_number": "0"}, format="json").status_code == 404

    url = reverse("payments:vendor-account-detail", args=[seller_account.id])
    response = api_client.patch(url, {"account_number": "0559999999"}, format="json")
    assert response.status_code == 200
    assert "changed" in mail.outbox[-1].subject


def test_seller_cannot_delete_an_account_with_payments(
    api_client, seller, seller_account, payment_submission_factory
):
    _, owner = seller
    payment_submission_factory(account=seller_account)
    api_client.force_authenticate(user=owner)

    url = reverse("payments:vendor-account-detail", args=[seller_account.id])
    assert api_client.delete(url).status_code == 409
    assert PaymentAccount.objects.filter(pk=seller_account.pk).exists()


@pytest.mark.parametrize("status", ["pending", "suspended"])
def test_unapproved_seller_cannot_manage_accounts(
    api_client, vendor_factory, user_factory, status
):
    owner = user_factory(role="vendor_admin", vendor=vendor_factory(status=status))
    api_client.force_authenticate(user=owner)
    assert api_client.get(reverse("payments:vendor-account-list")).status_code == 403


def test_customer_cannot_use_seller_account_endpoints(api_client, user):
    api_client.force_authenticate(user=user)
    assert api_client.get(reverse("payments:vendor-account-list")).status_code == 403
    assert api_client.get(reverse("payments:vendor-submission-list")).status_code == 403


def test_admin_moving_an_account_warns_the_old_seller(
    api_client, seller, seller_account, user_factory, vendor_factory
):
    _, owner = seller
    new_vendor = vendor_factory()
    api_client.force_authenticate(user=user_factory(role="admin"))

    url = reverse("payments:admin-account-detail", args=[seller_account.id])
    response = api_client.patch(url, {"vendor": str(new_vendor.id)}, format="json")

    assert response.status_code == 200, response.data
    assert response.data["vendor_name"] == new_vendor.name
    assert any(owner.email in m.to for m in mail.outbox)


def test_admin_can_list_only_grottomore_accounts(
    api_client, user_factory, seller_account, payment_account_factory
):
    platform = payment_account_factory()
    api_client.force_authenticate(user=user_factory(role="admin"))

    response = api_client.get(
        reverse("payments:admin-account-list"), {"vendor__isnull": "true"}
    )

    assert response.status_code == 200
    assert [a["id"] for a in response.data["results"]] == [str(platform.id)]


# Where shoppers see account numbers


def test_public_account_list_hides_seller_accounts(
    api_client, seller_account, payment_account_factory
):
    platform = payment_account_factory()
    response = api_client.get(reverse("payments:account-list"))
    assert [a["id"] for a in response.data] == [str(platform.id)]


def test_product_shows_seller_contact_and_payment_details(
    api_client, seller, seller_account, product_factory
):
    vendor, _ = seller
    vendor.whatsapp = "+233501112222"
    vendor.save()
    product = product_factory(vendor=vendor)

    response = api_client.get(reverse("products:product-detail", args=[product.id]))

    assert response.status_code == 200
    shown = response.data["vendor"]
    assert shown["phone"] == vendor.phone
    assert shown["whatsapp"] == "+233501112222"
    numbers = [a["account_number"] for a in shown["payment_accounts"]]
    assert numbers == [seller_account.account_number]


def test_order_shows_seller_accounts_to_its_shopper_only(
    api_client, user, user_factory, seller, seller_account, order_factory,
    payment_account_factory,
):
    vendor, owner = seller
    payment_account_factory(vendor=vendor, is_active=False)
    payment_account_factory()  # GrottoMore's own account: not for this order
    order = order_factory(user=user, vendor=vendor)
    url = reverse("orders:order-detail", args=[order.id])

    api_client.force_authenticate(user=user)
    shown = api_client.get(url).data["payment_accounts"]
    assert [a["id"] for a in shown] == [str(seller_account.id)]

    api_client.force_authenticate(user=owner)
    assert api_client.get(url).data["payment_accounts"] == []


def test_paid_order_no_longer_shows_accounts(
    api_client, user, seller, seller_account, order_factory
):
    vendor, _ = seller
    order = order_factory(user=user, vendor=vendor, status=Order.Status.PAID)
    api_client.force_authenticate(user=user)
    url = reverse("orders:order-detail", args=[order.id])
    assert api_client.get(url).data["payment_accounts"] == []


def test_platform_order_shows_grottomore_accounts(
    api_client, user, order_factory, payment_account_factory, seller_account
):
    platform = payment_account_factory()
    order = order_factory(user=user)
    api_client.force_authenticate(user=user)
    url = reverse("orders:order-detail", args=[order.id])
    shown = api_client.get(url).data["payment_accounts"]
    assert [a["id"] for a in shown] == [str(platform.id)]


# Paying a seller


def test_shopper_pays_seller_and_seller_is_notified(
    api_client, user, user_factory, seller, seller_account, order_factory
):
    vendor, owner = seller
    admin = user_factory(role="admin")
    order = order_factory(user=user, vendor=vendor, total=Decimal("80.00"))
    api_client.force_authenticate(user=user)

    response = submit(api_client, seller_account, order)

    assert response.status_code == 201, response.data
    assert Notification.objects.filter(
        recipient=owner, type=Notification.Type.PAYMENT_SUBMITTED
    ).exists()
    assert not Notification.objects.filter(recipient=admin).exists()


def test_cannot_pay_seller_into_someone_elses_account(
    api_client, user, seller, order_factory, payment_account_factory, vendor_factory
):
    vendor, _ = seller
    order = order_factory(user=user, vendor=vendor)
    api_client.force_authenticate(user=user)

    for wrong in (payment_account_factory(), payment_account_factory(vendor=vendor_factory())):
        response = submit(api_client, wrong, order)
        assert response.status_code == 400
        assert "account" in response.data
    assert not PaymentSubmission.objects.exists()


def test_one_payment_cannot_cover_two_sellers(
    api_client, user, seller, seller_account, order_factory, vendor_factory
):
    vendor, _ = seller
    mine = order_factory(user=user, vendor=vendor)
    other = order_factory(user=user, vendor=vendor_factory())
    api_client.force_authenticate(user=user)

    response = submit(
        api_client, seller_account, mine, order_ids=[str(mine.id), str(other.id)]
    )

    assert response.status_code == 400


# Seller reviews


@pytest.fixture
def seller_submission(user, seller, seller_account, order_factory, payment_submission_factory):
    vendor, _ = seller
    order = order_factory(user=user, vendor=vendor, total=Decimal("80.00"))
    s = payment_submission_factory(
        user=user, account=seller_account, amount_expected=Decimal("80.00")
    )
    s.orders.set([order])
    return s


def test_seller_lists_only_payments_made_to_them(
    api_client, seller, seller_submission, payment_submission_factory
):
    _, owner = seller
    payment_submission_factory()  # paid to GrottoMore
    api_client.force_authenticate(user=owner)

    response = api_client.get(reverse("payments:vendor-submission-list"))

    assert response.status_code == 200
    assert [s["id"] for s in response.data["results"]] == [str(seller_submission.id)]
    assert response.data["results"][0]["user_email"] == seller_submission.user.email


def test_seller_confirms_payment_and_order_becomes_paid(
    api_client, seller, seller_submission
):
    vendor, owner = seller
    api_client.force_authenticate(user=owner)

    response = api_client.post(
        reverse("payments:vendor-submission-confirm", args=[seller_submission.id])
    )

    assert response.status_code == 200, response.data
    seller_submission.refresh_from_db()
    assert seller_submission.status == PaymentSubmission.Status.CONFIRMED
    assert seller_submission.reviewed_by == owner
    assert seller_submission.orders.get().status == Order.Status.PAID
    note = Notification.objects.get(
        recipient=seller_submission.user, type=Notification.Type.PAYMENT_CONFIRMED
    )
    assert vendor.name in note.message


def test_seller_rejects_payment_with_reason(api_client, seller, seller_submission):
    _, owner = seller
    api_client.force_authenticate(user=owner)
    url = reverse("payments:vendor-submission-reject", args=[seller_submission.id])

    assert api_client.post(url, {}, format="json").status_code == 400
    response = api_client.post(url, {"reason": "No such transfer"}, format="json")

    assert response.status_code == 200
    seller_submission.refresh_from_db()
    assert seller_submission.status == PaymentSubmission.Status.REJECTED
    assert seller_submission.orders.get().status == Order.Status.PENDING


def test_seller_cannot_review_another_sellers_or_grottomores_payment(
    api_client, vendor_factory, user_factory, seller_submission, payment_submission_factory,
    order_factory,
):
    other_owner = user_factory(role="vendor_admin", vendor=vendor_factory())
    platform_submission = payment_submission_factory()
    platform_submission.orders.set([order_factory()])
    api_client.force_authenticate(user=other_owner)

    for s in (seller_submission, platform_submission):
        url = reverse("payments:vendor-submission-confirm", args=[s.id])
        assert api_client.post(url).status_code == 404
        s.refresh_from_db()
        assert s.status == PaymentSubmission.Status.SUBMITTED


def test_admin_can_still_step_in_on_a_seller_payment(
    api_client, user_factory, seller_submission
):
    api_client.force_authenticate(user=user_factory(role="admin"))
    url = reverse("payments:admin-submission-reject", args=[seller_submission.id])
    response = api_client.post(url, {"reason": "Disputed"}, format="json")
    assert response.status_code == 200


def test_seller_can_view_proof_screenshot_only_for_their_payments(
    api_client, seller, seller_submission, vendor_factory, user_factory
):
    from django.core.files.uploadedfile import SimpleUploadedFile

    seller_submission.screenshot = SimpleUploadedFile(
        "p.png", b"\x89PNG\r\n\x1a\n" + b"0" * 10, content_type="image/png"
    )
    seller_submission.save()
    url = reverse("payments:submission-screenshot", args=[seller_submission.id])
    _, owner = seller

    api_client.force_authenticate(user=owner)
    assert api_client.get(url).status_code == 200

    api_client.force_authenticate(
        user=user_factory(role="vendor_admin", vendor=vendor_factory())
    )
    assert api_client.get(url).status_code == 404
