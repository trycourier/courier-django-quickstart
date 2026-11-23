from django.db import transaction
from django.db.models.signals import post_save, pre_save
from django.dispatch import receiver
from django.utils import timezone

from .models import Order
from .notifications import notify_order_status


@receiver(pre_save, sender=Order)
def load_stored_status(sender, instance, raw, using, **kwargs):
    if not instance.pk or raw:
        return
    # Read the stored status inside a transaction, where a rolled-back save could
    # leave the remembered one wrong, and whenever there's none remembered: the
    # order was loaded without it, such as with Order.objects.only("total"), or
    # its last save was inside a transaction.
    if transaction.get_connection(using).in_atomic_block or not hasattr(instance, "_loaded_status"):
        instance._loaded_status = (
            Order.objects.using(using).filter(pk=instance.pk).values_list("status", flat=True).first()
        )


@receiver(post_save, sender=Order)
def notify_on_status_change(sender, instance, created, raw, using, **kwargs):
    previous = getattr(instance, "_loaded_status", None)
    status = instance.status
    if transaction.get_connection(using).in_atomic_block:
        # This save can still roll back, so forget the status. The next save
        # reads the stored one.
        instance.__dict__.pop("_loaded_status", None)
    else:
        instance._loaded_status = status

    # New orders, fixture loads, and saves that keep the status send nothing.
    if created or raw or status == previous:
        return

    # One key per status change. A later change back to the same status gets
    # a new one. Queue the send in Celery (see the guide) to retry it with
    # this key.
    key = f"order-{instance.number}-{status}-{timezone.now():%Y%m%d%H%M%S%f}"
    instance._pending_key = key

    def send():
        # Two changes in one transaction send only the last one.
        if instance._pending_key == key:
            notify_order_status(instance, key)

    # Send once the transaction commits, so a rolled-back save notifies nobody.
    # robust=True logs a failed send instead of raising it into your view.
    transaction.on_commit(send, robust=True)
