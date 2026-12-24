"""Clean-up outside our database: Cloudinary photos and wearable provider access.

Queued by account deletion (users.views.delete_account_api_jwt) once the user is gone, and
by fitness.views.add_image when a workout photo is replaced.
"""

import logging
import os

import cloudinary.uploader
import requests
from celery import shared_task

logger = logging.getLogger(__name__)

REQUEST_TIMEOUT = (5, 20)  # (connect, read) seconds


# Retried as a whole: deleting a photo that is already gone is not an error, and once the
# database rows are deleted nothing else remembers these IDs.
@shared_task(autoretry_for=(Exception,), retry_backoff=60, max_retries=5)
def delete_cloudinary_photos(public_ids):
    """Delete photos from Cloudinary by public ID."""
    for public_id in public_ids:
        # invalidate=True also clears the copies cached on Cloudinary's CDN.
        cloudinary.uploader.destroy(public_id, invalidate=True)


def send_revoke_request(device_type, access_token, refresh_token):
    """Send one provider's "end our access" request. Returns the response, or None for a
    provider we don't know how to revoke."""
    bearer = {"Authorization": f"Bearer {access_token}"}

    if device_type == "strava":
        # Strava accepts either token, so send the refresh token: it doesn't expire.
        return requests.post(
            "https://www.strava.com/oauth/revoke",
            auth=(os.environ.get("STRAVA_CLIENT_ID"), os.environ.get("STRAVA_CLIENT_SECRET")),
            data={"token": refresh_token},
            timeout=REQUEST_TIMEOUT,
        )
    if device_type == "whoop":
        return requests.delete(
            "https://api.prod.whoop.com/developer/v2/user/access", headers=bearer, timeout=REQUEST_TIMEOUT
        )
    if device_type == "oura":
        # Oura takes the token in the query string, on a POST (a GET answers 405).
        return requests.post(
            "https://api.ouraring.com/oauth/revoke", params={"access_token": access_token}, timeout=REQUEST_TIMEOUT
        )
    if device_type == "garmin":
        return requests.delete(
            "https://apis.garmin.com/wellness-api/rest/user/registration", headers=bearer, timeout=REQUEST_TIMEOUT
        )
    return None


@shared_task(bind=True, max_retries=3, default_retry_delay=60)
def revoke_wearable_access(self, device_type, access_token, refresh_token):
    """Ask a wearable provider to end our access to a deleted user's data.

    The tokens are passed in because the connection row was deleted with the user. Best
    effort: the account is already gone, so a provider that refuses is only logged.
    """
    try:
        response = send_revoke_request(device_type, access_token, refresh_token)
        status = response.status_code if response is not None else 200
    except requests.RequestException:
        status = None  # never reached the provider

    # Only the status is reported. The request error's own text includes the URL, and
    # Oura's URL carries the token.
    if status is None or status >= 500:
        raise self.retry(exc=RuntimeError(f"{device_type} revoke failed ({status})"))
    if status >= 400:
        logger.warning("%s refused to revoke access (%s)", device_type, status)
