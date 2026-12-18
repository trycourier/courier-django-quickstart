import logging

from django.db import transaction
from django.db.models.signals import post_save, pre_save
from django.dispatch import receiver
from django.utils import timezone

from .models import Order
from .notifications import notify_order_status

logger = logging.getLogger(__name__)


@receiver(pre_save, sender=Order)
def load_stored_status(sender, instance, raw, using, **kwargs):
    if not instance.pk or raw:
        return
    # Read the stored status when none is remembered, or in a transaction, where a rollback can leave it wrong.
    if transaction.get_connection(using).in_atomic_block or not hasattr(instance, "_loaded_status"):
        instance._loaded_status = (
            Order.objects.using(using).filter(pk=instance.pk).values_list("status", flat=True).first()
        )


@receiver(post_save, sender=Order)
def notify_on_status_change(sender, instance, created, raw, using, **kwargs):
    # Clear any error from an earlier save, so the caller only sees this save's result.
    instance._send_error = None
    previous = getattr(instance, "_loaded_status", None)
    status = instance.status
    if transaction.get_connection(using).in_atomic_block:
        # This save can still roll back, so the next save reads the stored status.
        instance.__dict__.pop("_loaded_status", None)
    else:
        instance._loaded_status = status

    # New orders, fixture loads, and saves that keep the status send nothing.
    if created or raw or status == previous:
        return

    # The timestamp gives a later change back to this status its own key.
    key = f"order-{instance.number}-{status}-{timezone.now():%Y%m%d%H%M%S%f}"
    instance._pending_key = key

    def send():
        # Two changes in one transaction send only the last one.
        if instance._pending_key != key:
            return
        instance._send_error = None
        try:
            notify_order_status(instance, key)
        except Exception as error:
            # The save already committed, so log the failed send and keep it for the caller, instead of raising.
            logger.exception("Courier send for order %s failed", instance.number)
            instance._send_error = error

    # After commit, so a rollback notifies nobody.
    transaction.on_commit(send)
