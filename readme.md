# Trail Camera Monitor for Home Assistant

Trail Camera Monitor lets you check on remote cameras, observe wildlife and save photos and videos in Home Assistant.

This is Russell Conard’s personal fork of [Tom Goetz’s original integration](https://github.com/Malklor/ha_command_integration) (@Malklor). It retains the original [MIT license](LICENSE) and copyright notice.

**HD requests stay in the camera app.** Home Assistant downloads media already available in your account, including videos you request on your phone. It cannot order HD media, change tags or trigger new captures.

This is an unofficial community project. The camera manufacturer does not sponsor or endorse it.

## Install this fork

1. In HACS (Marketplace), open **Custom repositories**. Add `https://github.com/rconard/ha_command_integration` as an **Integration**.
2. Download **Trail Camera Monitor** from this fork. Restart Home Assistant if Marketplace shows a pending restart.
3. Under **Settings → Devices & services → Add integration**, search for **Trail Camera Monitor** and sign in with your camera account.

This fork shares the upstream integration’s technical domain, `stealthcam_command`. Only install one version at a time.

## What you can see in Home Assistant

Every five minutes, Home Assistant checks the camera service for updates. You can check battery level, cellular signal, free storage and the last check-in for each camera. You can also view the latest image and browse up to 36 recent captures per camera. Their positions shift as new images arrive, so use the capture GUID to identify the same photo across updates.

Activity summaries show when each camera last recorded something and which time of day had the most captures. They use the first page across the account. The integration requests 600 captures, but the service can return fewer. A busy camera can shorten the history available for other cameras, even within the past 24 hours. Labels come from the camera service and may be inaccurate.

## Use the camera service data

In Home Assistant, open **Developer Tools → States** and find the camera’s **Trail Cam** or **Photo 1** entity. Copy its entity ID for use in templates. The following attributes preserve the service’s field names, capitalization, nested values and data types, apart from credential filtering.

| Attribute | Where to find it | Contents |
| --- | --- | --- |
| `vendor_device` | Trail Cam | Camera registration and settings returned by the device list |
| `vendor_status` | Trail Cam | Most recent status record |
| `vendor_capture` | Trail Cam and Photo 1–36 | The latest-image record on Trail Cam or the corresponding history record on a photo slot. The two endpoints can supply different fields for the same image. |
| `vendor_tags` | Trail Cam and Photo 1–36 | All matching tag names found by the separate cloud tag lookup, in service order |

To display the labels on a dashboard, paste this into a Markdown card and substitute your entity ID.

```jinja
{% set photo = 'camera.garden_photo_1' %}
{{ (state_attr(photo, 'vendor_tags') or []) | join(', ') or 'No cloud tags found' }}
```

The tag lookup asks for up to 600 images per tag. Trail Cam reports `tag_lookup` as `ok`, `partial` (a query failed or reached the page limit) or `unavailable` (the tag list could not be read). The service may impose its own page limits. An empty list can mean the lookup failed or the image fell outside that window. Check `vendor_capture` for labels or flags supplied directly with the image. Fields vary by camera and account.

Trail Cam exposes the account's tag names in `available_tags` and the counts observed for that camera in `tag_counts`. The `tags` attribute combines labels from cloud searches, capture records and available detail metadata. It can contain several labels. The original service values remain in the vendor records.

The existing `tag` attribute selects a single normalized label for compatibility. The integration calculates the category sensors locally. For example, consecutive captures with the same buck or doe label count once in the corresponding sensor. These counts cannot tell you how many individual animals appeared. Use the vendor attributes when you need the source values.

## Automations and history

Each camera has an **Activity** event entity. In the automation editor, select that entity and the event type you want. Use the triggering state’s attributes to identify each capture in a burst. The photo slots can shift before the automation runs.

| Event type | When it fires | Attributes |
| --- | --- | --- |
| `photo` or `video_preview` | A new GUID appears in the cloud history | `guid`, `created_at`, `is_video`, `vendor_tags`, `tag_lookup` |
| `video_saved` | An MP4 finishes downloading locally | `guid`, `local_file` |

Each camera also has a **Tag Activity** event entity. Choose `person_tagged` for a new person label or `tags_added` for other additions. The event includes `guid`, `created_at`, `added_tags`, `tags` and `is_person`. For multiple images use the triggering event's attributes. A single person can appear in many captures.

**Person-Tagged Captures** is a count within the available history. It recognizes the labels Person, People, Human and Humans (case insensitive) and explicit person flags. It does no image analysis. A missing label cannot establish that an area is clear. The service may skip recognition on video previews. Manual tags, delayed processing and newly retrieved detail records can also cause events long after capture.

The first successful poll establishes a baseline for captures. Later polls process new records in reverse feed order and remember up to 1,200 GUIDs per camera in memory. A label added later triggers Tag Activity without repeating the camera capture event. Previously seen labels are suppressed within the same in-memory window. Polling can miss captures during downtime or if more than one page arrives between polls. A newly indexed older capture can trigger an event. The event time is when Home Assistant saw the change.

**Last Check-In** and **Last Capture** are timestamp sensors. Timestamps without an offset are interpreted as UTC. Use numeric thresholds for battery, storage, **Captures Last 24 Hours**, **Videos Last 24 Hours** or **Pending Video Downloads**. Pending Video Downloads counts tracked orders waiting for local retrieval. It stays unknown if local video tracking has not run.

For power alerts, check **Battery** and **External Battery** separately. Each also has a voltage sensor. **Raw RSSI** preserves the reported number without assuming dBm. **Camera Error Code** reports the vendor’s raw error value.

The full vendor records, direct links and repeated photo lists are available in live camera state. The integration excludes those large attributes from Recorder history. Use the smaller sensor states for longer-term trends.

## Privacy and account access

Home Assistant stores the camera account email and password in the integration entry. The integration connects to `app.stealthcamcommand.com` and accepts media from that host and `cdn.stealthcamcommand.com`. It also accepts signed still images from `s3.us-east-1.amazonaws.com/prod.env.sc/` when the camera ID and capture GUID match. The still image client uses a separate session without the account token. Downloads reject redirects.

Entity attributes can include GPS coordinates, direct media links, camera identifiers, activity, cloud tags and weather measurements. Treat entity history, backups and exports as private. Redact credentials, coordinates, identifiers, media links and personal images before sharing diagnostics.

## Capture archive

Version 1.7 saves captures permanently under `stealthcam_command/<entry ID>/` in Home Assistant's writable local media directory. It reuses matching files from the old rolling cache and leaves the originals in place. Each camera and capture has a stable identity. A camera rename leaves earlier folders intact.

```text
Garden_42/2026/12/13/16-06-44_<capture GUID>/
    metadata.json
    frame_1.jpg
    frame_2.jpg
    frame_3.jpg
    thumbnail_1.png
    thumbnail_2.png
    thumbnail_3.png
    preview.gif
    video.mp4
```

Only available files appear. For a three-frame video preview the camera entity prefers **preview.gif**. It loops indefinitely with 1.5 seconds per frame at the original pixel dimensions. GIF uses a limited color palette. The original JPEGs retain their full color and quality. Thumbnails labeled PNG that contain JPEG data are saved as JPEGs without converting their contents. A client that displays only a still can open the saved GIF directly. A single photo stays a photo. Where supplied, the archive saves standard, thumbnail, HD, colorized and enhanced colorized images separately. It never submits a colorization or HD order.

Use `preferred_file` for the preview, `local_files` for all saved media and `metadata_file` for the JSON record. The record separates the history, latest and individual detail responses when available. It includes observed tags, the file inventory and outstanding items. Temporary URL signatures and credential fields are omitted. The camera status at discovery is labeled `observed_status` because it can be much newer than the capture. Treat the entire archive as private.

Home Assistant shows 36 moving slots per camera. The archive also walks older cloud history one page at a time, using the actual number of records returned. After reaching the end it checks older pages again daily. Each refresh starts up to 60 capture jobs within a 35-second work budget. Backfill resumes across restarts. On the Trail Cam entity, `archive` reports indexed captures, pending work, saved images, GIFs, videos, matched detail records and history scan status. An unavailable detail record can remain pending even if all preview files are present. Each populated photo slot exposes the saved `vendor_detail`, `archive_missing` files and `archive_unsupported` fields. Unknown links are never followed automatically.

There is no automatic deletion. Keep backups and monitor disk space. The archive pauses when free space falls below 560 MiB. Still images are limited to 12 MiB each. GIF generation requires three equally sized JPEGs of up to 12 megapixels each and a result of at most 48 MiB. Keep the entry's SQLite index in the configuration directory alongside the archive when moving installations.

## Videos requested on your phone

Request HD videos in the camera app. Home Assistant checks the same cloud account independently. It can retrieve completed orders from any user of the account.

The integration checks the newest page and rotates through older records when needed. It looks back 14 days plus a day of grace. It remembers pending orders across restarts and continues checking them beyond that window, up to eight per poll. An extended outage can cause it to miss an order entirely.

Before downloading a video, the integration checks the camera ID, capture GUID, media type and completion status against fresh metadata. If only a generic photo completion status is available, the record must also contain a matching HD MP4 link. Missing or inconsistent metadata can prevent a download.

Completed videos are saved as `video.mp4` in the capture folder. Backfill also checks older completed orders. A saved MP4 prevents repeat downloads. Each file is limited to 128 MiB. The worker checks for 256 MiB of free space beyond the transfer budget. Removing the integration entry leaves the media and the corresponding `stealthcam_videos_<entry ID>.json` tracking file and `.sqlite3` index in the configuration directory.

## Development status

This fork is undergoing integration testing. Live verification of pagination, completion fields, video downloads and provider billing is still pending. The offline tests use synthetic data and mock network requests. Run them from the repository root with Pillow installed in your Python environment.

    python -I -B -m unittest discover -s tests -v
