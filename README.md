# Stealth Cam COMMAND for Home Assistant

This fork reads camera telemetry and photos from COMMAND. It polls every five minutes and exposes a latest-image camera and 36 recent capture slots per device. The account-wide history request covers up to 600 captures, so a quiet camera may have fewer than 36 available. Slots move as captures arrive. Use the photo GUID to identify a capture.

## What stays in Home Assistant

The entities intentionally expose GPS, direct media URLs, camera identifiers, person and animal detections, recent activity, existing cloud tags and available weather measurements. Treat entity state, history and exports as private. Redact URLs, identifiers, coordinates, credentials and images before sharing troubleshooting information.

The account email and password are stored in the Home Assistant integration entry. The integration signs in to app.stealthcamcommand.com and reads device, image and tag data. It has no action to order HD media, change tags or trigger new captures.

## Local media

During each refresh the integration saves existing media under the local media directory in stealthcam_command/<entry ID>. Capture attributes list successful paths in local_files. This is a rolling cache, unsuitable as the only copy of important photos. The default limit is 512 MiB per entry. Old integration files outside the current capture set are evicted first when space is needed. If current files alone fill the budget, additional downloads are skipped. The worker stops starting new transfers after 45 seconds and retries on later polls while records remain in the feed.

Photos prefer an existing HD file, then the standard image, then a thumbnail. For videos the camera entity displays one still and the cache saves every supplied matching numbered preview JPEG. The integration never submits an upgrade request.

## Manual orders in the COMMAND mobile app

Request HD videos in COMMAND on your phone. Home Assistant requires no mobile integration. It reads the shared COMMAND account every five minutes. It checks the newest 600 records and rotates through one additional 600-record history page per poll when needed. The 36 gallery slots do not limit video tracking.

For a 14-day ordering window, discovery includes one additional day to allow for polling and late orders. Existing ready clips in this interval are eligible on first startup. The integration cannot identify the person or app that placed an order. It remembers pending camera and capture IDs in a per-entry JSON file in the config directory and continues checking them after the window closes and across restarts. It checks up to eight tracked records per pass. An order never seen during the discovery window can be missed, for example during an extended outage.

A matching device, capture GUID, video type and explicit Completed status in fresh detail metadata are required before the authenticated file download. When only a generic photo status is present, a matching HD MP4 link on the COMMAND CDN must also be present in the detail record. The integration does not use the download route to probe availability. The app's HD Video Ready control was observed fetching from /api/v2/file-proxy/image/{capture_id}/{device_id}/hd. The GET method, response format, status fields, account billing behavior and pagination still need live confirmation. Unexpected or missing metadata can prevent download. No upgrade or cancellation endpoint is implemented.

Video files are stored under the local media directory in stealthcam_command/<entry ID>/videos. Each camera ID and capture GUID maps to one MP4. A file still present prevents another download. These files are retained separately from the rolling photo cache. Monitor free space. Transfers reject redirects, stop above 128 MiB per file and reserve at least 256 MiB of free space beyond the transfer budget. Removing the integration entry does not delete its media folder or the corresponding stealthcam_videos_<entry ID>.json tracking file in the config directory. Review those files separately when retiring the account. The worker retries pending or unsuccessful retrievals on later polls.

## Photo host approval

Only app.stealthcamcommand.com and cdn.stealthcamcommand.com are approved. Unknown hosts remain blocked even when their URLs appear in entity attributes.

The photo client uses a separate session without the account token. It accepts direct HTTPS JPEG or PNG files up to 12 MiB and rejects redirects. The numbered JPEG pattern was observed in the web viewer. Verify the account feed supplies the corresponding frame URLs before deployment.

## Development status

This branch is undergoing offline testing. The config entry and physical device ID are part of entity identity, so existing upstream installations would require a migration. The first fork build is version 1.5.0.

Run the offline tests from the repository root with the following command.

    python -I -B -m unittest discover -s tests -v

These tests use synthetic records and replace the HTTP library. They do not start Home Assistant or use a real account.
