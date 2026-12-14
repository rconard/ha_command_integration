# Trail Camera Monitor for Home Assistant

Trail Camera Monitor lets you check on remote cameras, observe wildlife and save photos and videos in Home Assistant.

This is Russell Conard’s personal fork of [Tom Goetz’s original integration](https://github.com/Malklor/ha_command_integration) (@Malklor). It retains the original [MIT license](LICENSE) and copyright notice.

**HD requests stay in the camera app.** Home Assistant downloads media already available in your account, including videos you request on your phone. It cannot order HD media, change tags or trigger new captures.

This is an unofficial community project. The camera manufacturer does not sponsor or endorse it.

## Install this fork

Use Home Assistant Core 2025.8 or later. The optional analysis settings use Home Assistant’s reloadable options flow. Compatibility tests target Core 2026.12.2. The integration uses Home Assistant’s own Python environment and needs no GPU, extra app, separate AI Task integration or startup scripts.

1. In HACS (Marketplace), open **Custom repositories**. Add `https://github.com/rconard/ha_command_integration` as an **Integration**.
2. Download **Trail Camera Monitor** from this fork. Restart Home Assistant if Marketplace shows a pending restart.
3. Under **Settings → Devices & services → Add integration**, search for **Trail Camera Monitor** and sign in with your camera account. The same form has an optional, masked **Gemini API key** field for capture analysis. Leave it blank for camera-only operation.

If the camera service rejects a saved login, complete the repair prompt with the new password for the same account. This preserves the archive, Gemini settings and usage. Add a different account separately.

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
| `video_saved` | An AVI or MP4 finishes downloading locally | `guid`, `local_file` |

Each camera also has a **Tag Activity** event entity. Choose `person_tagged` for a new person label or `tags_added` for other additions. The event includes `guid`, `created_at`, `added_tags`, `tags` and `is_person`. For multiple images use the triggering event's attributes. A single person can appear in many captures.

**Person-Tagged Captures** is a count within the available history. It recognizes the labels Person, People, Human and Humans (case insensitive) and explicit person flags. It does no image analysis. A missing label cannot establish that an area is clear. The service may skip recognition on video previews. Manual tags, delayed processing and newly retrieved detail records can also cause events long after capture.

The first successful poll establishes a baseline for captures. Later polls process new records in reverse feed order and remember up to 1,200 GUIDs per camera in memory. A label added later triggers Tag Activity without repeating the camera capture event. Previously seen labels are suppressed within the same in-memory window. Polling can miss captures during downtime or if more than one page arrives between polls. A newly indexed older capture can trigger an event. The event time is when Home Assistant saw the change.

**Last Check-In** and **Last Capture** are timestamp sensors. Timestamps without an offset are interpreted as UTC. Use numeric thresholds for battery, storage, **Captures Last 24 Hours**, **Videos Last 24 Hours** or **Pending Video Downloads**. Pending Video Downloads counts tracked orders waiting for local retrieval. It stays unknown if local video tracking has not run.

For power alerts, check **Battery** and **External Battery** separately. Each also has a voltage sensor. **Raw RSSI** preserves the reported number without assuming dBm. **Camera Error Code** reports the vendor’s raw error value.

The full vendor records, direct links and repeated photo lists are available in live camera state. The integration excludes those large attributes from Recorder history. Use the smaller sensor states for longer-term trends.

## Privacy and account access

Home Assistant stores your camera account email, password and optional Gemini API key in the same config entry. Protect access to the configuration directory and backups. The integration connects to `app.stealthcamcommand.com` and accepts media from that host and `cdn.stealthcamcommand.com`. It also accepts signed still images and completed AVI files from `s3.us-east-1.amazonaws.com/prod.env.sc/`. Stills must match the camera ID and capture GUID. An AVI requires the additional checks below. These downloads use separate sessions without the camera account token. Downloads reject redirects.

Entity attributes can include GPS coordinates, direct media links, camera identifiers, activity, cloud tags and weather measurements. Treat entity history, backups and exports as private. Redact credentials, coordinates, identifiers, media links and personal images before sharing diagnostics.

## Capture archive

The integration saves captures permanently under `stealthcam_command/<entry ID>/` in Home Assistant’s writable media directory. It prefers the `local` alias and can also use a single custom media directory. With several directories and no `local`, downloads stay off. In that case configure `local` for this archive. Only allow trusted writers on that filesystem. Analysis can upload JPEGs already present there. Use the same directory across upgrades and restore the media and index together. It reuses matching files from the old rolling cache and leaves the originals in place. Each camera and capture has a stable identity. A camera rename leaves earlier folders intact.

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
    video.avi
    analysis.json
```

Only available files appear. For a three-frame video preview the camera entity prefers **preview.gif**. It loops indefinitely with 1.5 seconds per frame at the original pixel dimensions. GIF uses a limited color palette. The original JPEGs retain their full color and quality. Thumbnails labeled PNG that contain JPEG data are saved as JPEGs without converting their contents. A client that displays only a still can open the saved GIF directly. A single photo stays a photo. Videos keep their original AVI or MP4 format. The optional `analysis.json` appears only for captures processed by the analysis feature. Where supplied, the archive saves standard, thumbnail, HD, colorized and enhanced colorized images separately. It never submits a colorization or HD order.

Use `preferred_file` for the preview, `local_files` for all saved media and `metadata_file` for the JSON record. The record separates the history, latest and individual detail responses when available. It includes observed tags, the file inventory and outstanding items. Temporary URL signatures and credential fields are omitted. The camera status at discovery is labeled `observed_status` because it can be much newer than the capture. Treat the entire archive as private.

Home Assistant shows 36 moving slots per camera. The archive also walks older cloud history one page at a time, using the actual number of records returned. After reaching the end it checks older pages again daily. Each refresh starts up to 60 capture jobs within a 35-second work budget. Backfill resumes across restarts. On the Trail Cam entity, `archive` reports indexed captures, pending work, saved images, GIFs, videos, matched detail records and history scan status. An unavailable detail record can remain pending even if all preview files are present. Each populated photo slot exposes the saved `vendor_detail`, `archive_missing` files and `archive_unsupported` fields. Unknown links are never followed automatically.

There is no automatic deletion. Keep backups and monitor disk space. The archive pauses when free space falls below 560 MiB. Still images are limited to 12 MiB each. GIF generation requires three equally sized JPEGs of up to 12 megapixels each and a result of at most 48 MiB. Keep the entry's SQLite index in the configuration directory alongside the archive when moving installations.

## Videos requested on your phone

Request HD videos in the camera app. Home Assistant checks the same cloud account independently. It can retrieve completed orders from any user of the account.

The integration checks the newest page and rotates through older records when needed. It looks back 14 days plus a day of grace. It remembers pending orders across restarts and continues checking them beyond that window, up to eight per poll. An extended outage can cause it to miss an order entirely.

Before downloading a video, the integration checks the camera ID, capture GUID, media type and completion status against fresh metadata. An MP4 needs a completed video status or a completed generic HQ status with a matching MP4 link. AVI deliveries can use a separate asset ID. For those, the integration requires two completed records for the same camera and capture. The relative HQ path in the detail record must match a freshly signed history link in the exact vendor bucket under that camera’s `hq/` directory. A transcode can remain in progress even when the original AVI is available. The download must have a valid AVI header and match the advertised length. Missing or inconsistent metadata can prevent a download.

Completed videos are saved as `video.avi` or `video.mp4` in the capture folder. Backfill also checks older completed orders. A saved video prevents repeat downloads. The original AVI may need a separate player if your browser cannot play it. The GIF and original still frames stay available. Each file is limited to 128 MiB. The worker checks for 256 MiB of free space beyond the transfer budget. Removing the integration entry leaves the media and the corresponding `stealthcam_videos_<entry ID>.json` tracking file and `.sqlite3` index in the configuration directory.

## Optional capture analysis

**Analysis is off by default.** The camera archive, vendor tags and mobile HD workflow work independently. Enabling analysis sends images to Google and can incur API charges. This feature calls **Gemini 4 Hydrogen** directly. It works independently of Home Assistant’s Google integration and does not read its credentials.

1. Create a dedicated key in [Google AI Studio](https://aistudio.google.com/apikey) with access to `gemini-4-hydrogen`. Follow [Google’s key restriction guidance](https://aistudio.google.com/docs/api-key#restricting-keys) and restrict the key to the Gemini API. Enter it beside your camera email and password during initial setup. For an existing installation, open **Settings → Devices & services → Trail Camera Monitor**, then choose **Reconfigure** from the account menu. The integration checks the [model catalog](https://aistudio.google.com/api-reference/models/get-model) without sending photos or generating content. Saving the key alone leaves analysis off.
2. Check that the local archive works. Open **Configure** on that camera account, enable analysis, and choose cameras and capture types. Single photos and three-frame previews are independently selectable. An optional city or region helps with wildlife identification. Use only place names you want to send to Google. Never paste credentials into this field. You can override it per camera.
3. Set the maximum number of attempts per Home Assistant local day. All selected cameras on this account share the allowance. Each additional account has its own limit. Review the destination, cameras, region and limit, then confirm uploads. Saving reloads the camera entry.
4. Watch **Analysis Status** and **Attempts Today**. To stop new submissions, turn off analysis in **Configure**. A request already in progress may complete and incur charges. Disabling a sensor or event entity only hides that entity.

**Replacing or removing a key** uses **Reconfigure**. The existing key is never displayed. Each saved key is an independent copy. If you reuse a key from another integration, changing it there does not update this entry. Revoking the shared key at Google affects every client that uses it. Saving a change disables analysis and retires unsent work. Earlier observations and daily usage remain intact. Select **Configure** to approve new uploads after replacing a key. Removing the key locally leaves the Google credential active until you revoke it in Google AI Studio.

### What leaves Home Assistant

For a new still, Google receives one full-size JPEG. For a new video preview it receives all three full-size JPEGs in order in one request, even if other downloads are pending. The prompt includes the recorded capture time with offset, frame order, color or monochrome appearance, and any region you entered. It asks about observable people and animals. No video files, generated GIF, vendor labels, account credentials, camera names or device IDs are included in that prompt.

The worker strips EXIF, GPS and comments from temporary JPEG copies and checks that decoded pixels match the originals. Only supported baseline JPEGs qualify. **Visible details can still identify people and places.** The worker prepares the copies in memory. It sends the key only to the fixed Google API host `generativelanguage.googleapis.com` in the `x-goog-api-key` header. Redirects are disabled. The camera login is used only for the camera service. Google's processing, retention and pricing terms apply. Treat the archive, event history, configuration and backups as private.

### Freshness and recovery

Both capture time and first discovery must be within the current opt-in period. No historical analysis runs on installation. A missing time offset or conflicting capture identity prevents submission. Incomplete previews wait for all three frames. Unsent jobs expire **24 hours after capture or first discovery, whichever comes first**, including while Google is unavailable or the daily allowance is exhausted. Overlapping camera selections across accounts are blocked.

Changing cameras, capture types or regions starts a fresh enrollment for the account. Changing the limit preserves the queue and prior attempts. A failed credential or model check pauses uploads. If the key is invalid, replace it using **Reconfigure**. A rate-limit response pauses new submissions for an hour. A Home Assistant timezone change also requires review.

The local index reserves an attempt before dispatch. Timeouts and interruptions count against the allowance and are never resubmitted automatically. After three consecutive unsuccessful calls the worker pauses for an hour. Saving a returned result can retry locally without contacting Google again. Back up the SQLite index with the archive and configuration. Existing `gemini.json` or `analysis.json` files suppress repeat submissions.

**Migrating from a separate observer** — Stop and disable the old observer first. Running both can duplicate charges. This integration blocks submissions while a Trail Observer entry is active. It cannot prevent an older program from submitting independently. The daily allowance belongs to the local account index. Recreating an entry, restoring a stale backup, switching Home Assistant servers or retiring a separate observer can leave earlier attempts uncounted. Reconcile the reservations or wait until the next local day before enabling uploads. Keep the old sender disabled. Never restore an old sender with its original queue.

| Analysis Status | What to check |
|---|---|
| `idle` or `analyzing` | The worker is waiting for eligible images or processing a capture. |
| `daily_limit`, `rate_limited` or `failure_backoff` | Check today’s attempts and Google quotas. Reloading does not clear the pause. |
| `legacy_active` or `duplicate_camera` | Disable the separate observer or deselect overlapping cameras on the other account. |
| `camera_unavailable` | Check camera connectivity and login. A failed or stale refresh pauses submissions. A missing camera’s jobs expire normally. |
| `invalid_key`, `model_unavailable`, `request_rejected` or `check_key` | Check API access, model and integration version. Use Reconfigure and approve uploads again after correcting the problem. |
| `timezone_changed` or `clock_changed` | Correct the clock or review the local timezone and confirm the settings again. |
| `save_conflict` | Check the affected capture directory and existing JSON. The received response stays in the index. Local publication retries hourly without another API call. |
| `media_unavailable`, `processing_error` or `ledger_error` | Check the media directory, free space, file permissions and matching index backup. A missing ledger stops submissions. |

### Observations and automations

A new `analysis.json` beside the images stores the request parameters, attachment dimensions and hashes, the complete successful Gemini API response, validated observation, timing and available usage data. The original images and the vendor's `metadata.json` remain separate. A service failure records the error category. An interrupted attempt can have an unknown outcome.

Each selected camera has its own **AI Observation** event. Use the triggering event's attributes for that capture. No account-wide observation fires.

| Event type | Meaning |
|---|---|
| `person_detected` | A person was recognized, possibly alongside animals. |
| `animal_detected` | An animal was recognized without a confirmed person. |
| `uncertain` | A possible subject was seen without confirmation. |
| `no_subject` | Neither subject was recognized. Poor visibility can still hide a subject. |
| `analysis_failed` | The call failed or returned no usable classification. |

For a person alert, choose `person_detected`. For **all** animal sightings, check the triggering state's `animal` attribute for `present` so mixed scenes qualify. In a state-triggered automation, the template is `{{ trigger.to_state.attributes.get('animal') == 'present' }}`. Ignore startup and unavailable transitions. Use `captured_at` to filter delayed observations.

On Core 2026.12+, this example creates a local notification for a confirmed person within 15 minutes of capture. Replace the example entity with your camera’s AI Observation event. It does not order a video.

```yaml
alias: Recent person on garden camera
triggers:
  - trigger: event.received
    target:
      entity_id: event.garden_ai_observation
    options:
      event_type:
        - person_detected
conditions:
  - condition: template
    value_template: >-
      {% set captured = as_timestamp(trigger.to_state.attributes.get('captured_at'), 0) %}
      {{ 0 <= as_timestamp(now()) - captured <= 900 }}
actions:
  - action: persistent_notification.create
    data:
      title: Garden camera
      message: "Person detected at {{ trigger.to_state.attributes.captured_at }}"
mode: queued
```

`preview` is a Media Source URI. `record` is the path to `analysis.json` relative to the configured media directory. Open JSON on the private filesystem. Home Assistant’s Media Source plays media files only.

The event includes `capture_id`, `camera_id`, `frames`, `completed_at`, `preview`, `record`, `total_tokens` and `estimated_usd`. It can include `person`, `animal`, supporting frame numbers, visibility, other motion and validation warnings. Confirmed subjects can have a `summary`, `animals` list, `animal_description` and `human_description` as applicable. Missing fields are unknown. Treat generated text as untrusted data. Events are best effort. A crash can prevent delivery and old alerts are never replayed. Use the archive for historical review.

### Metering and cost

| Scope | Entities |
|---|---|
| Account | Lifetime attempts, attempts without usage, expired and failed captures, image, prompt text, total input, reported cached input, thinking, visible output and total tokens, and estimated USD |
| Current period | Attempts and allowance remaining today, tokens and estimated USD today, estimated USD this month, queue depth and status |
| Camera | Last person and animal detection times. Per-camera attempts, tokens and USD are available as disabled-by-default entities. |

Lifetime totals support long-term statistics. **Attempts are local counts. Token meters use only Google data. Dollar values are estimates.** Missing counts are unknown. When some calls lack usage data, token and cost totals cover only the measured calls. **Attempts Without Usage** tracks gaps, including interrupted calls which may still cost money.

[Google's response metadata](https://aistudio.google.com/api-reference/generate-content) can include total, input, cached, thinking, visible output and modality-specific counts. If Google reports a positive total, visible output and thinking with an empty input count and no tools, the difference is labeled inferred input. Only Google's explicit modality breakdown can populate the image and text meters. The integration never guesses from pixels, text length or a previous request.

The December 2026 [standard Hydrogen rates](https://aistudio.google.com/docs/pricing#gemini-4-hydrogen) used here are $1.50 per million uncached input tokens, $0.075 per million reported cached input tokens and $7.50 per million output tokens including thinking. The calculation assumes uncached input unless Google reports a cache hit. [Implicit caching](https://aistudio.google.com/docs/caching) depends on a matching prefix across requests. The rates are a dated snapshot. Check current pricing and Google billing records for discounts, cache writes and other charges.

The integration uses the counts returned by the original `generateContent` request. There is no extra request for counting tokens. It opts out of new cache writes with [Google’s cache control](https://aistudio.google.com/docs/caching?generate-content=true#opt-out-cache-writes). Google states that this setting takes effect on January 12, 2027. A cache read can still occur.

## Development status

This fork uses an unofficial camera API. Vendor responses can vary by camera model and subscription. The cost meters estimate charges from reported usage. Only the provider’s billing statement confirms the amount billed. The offline tests use synthetic data and mock network requests. Run them from the repository root with Pillow installed in your Python environment.

    python -I -B -m unittest discover -s tests -v

Additional local compatibility tests use Home Assistant Core and mocked Google HTTP responses and camera login. With Core and its dependencies installed, run the following from the repository root.

    python -B -m unittest discover -s tests -p "ha_*.py" -v
