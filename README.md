# Trail Camera Monitor for Home Assistant

This is Russell Conard’s personal fork of [Tom Goetz’s original integration](https://github.com/Malklor/ha_command_integration) (@Malklor). The original [MIT license](LICENSE) and copyright notice are preserved.

I maintain this fork for my own Home Assistant installation. I use it to monitor trail cameras, observe wildlife and retrieve photos and videos that are already available in my account. I removed features that could automatically request additional cellular transfers. The integration has no action to order HD media, change tags or trigger new captures.

This is an unofficial community project. The camera manufacturer does not sponsor or endorse it.

## What the sensors report

Home Assistant checks the camera service every five minutes. Each camera has a latest image and up to 36 recent capture slots. The slots shift as captures arrive. Use the capture GUID to identify a photo across updates.

The activity sensors use the newest 600 captures across the account. A busy camera can shorten the history available for other cameras, including the last 24 hours.

- **Last Capture** shows the newest available capture time, regardless of what triggered the camera.
- **Peak Capture Window** shows when the most captures occurred in the available history.
- **Buck Detections** and **Doe Detections** count consecutive captures with the same label as one detection. Generic deer and fawn labels remain separate. These labels come from the service and can be inaccurate.
- **Person-Tagged Captures** counts images or video captures tagged as containing a person. One person can appear in multiple captures.

The integration keeps its original technical domain, storage paths and entity identifiers so existing installations can recognize it. Some older attribute names still contain `hits` for compatibility.

## Privacy and account access

Home Assistant stores the camera account email and password in the integration entry. The integration connects to `app.stealthcamcommand.com` and accepts media from that host and `cdn.stealthcamcommand.com`. The still image client uses a separate session without the account token. Downloads reject redirects.

Entity attributes can include GPS coordinates, direct media links, camera identifiers, activity, cloud tags and weather measurements. Treat entity history, backups and exports as private. Redact credentials, coordinates, identifiers, media links and personal images before sharing diagnostics.

## Photos and video previews

During each refresh the integration saves media under `stealthcam_command/<entry ID>/` in the local media directory. The `local_files` attribute lists saved files. The integration prefers an existing HD photo, then the standard image, then a thumbnail. For video previews, it saves matching numbered JPEG frames and displays one still.

The rolling image cache allows 512 MiB per account and 12 MiB per JPEG or PNG. When space runs low it removes older files outside the current capture set first. If current files fill the budget, new downloads wait. The worker stops starting new transfers after 45 seconds and retries on later polls while the captures remain available. Keep a separate copy of important photos.

## Videos requested on your phone

Request HD videos in the camera app. Home Assistant checks the same cloud account independently. It can retrieve completed orders from any user of the account.

The integration checks the newest 600 records and rotates through one additional page of up to 600 older records per poll when needed. It looks back 14 days plus a day of grace. It remembers pending orders across restarts and continues checking them beyond that window, up to eight per poll. An extended outage can cause it to miss an order entirely.

Before downloading a video, the integration checks the camera ID, capture GUID, media type and completion status against fresh metadata. If only a generic photo completion status is available, the record must also contain a matching HD MP4 link. Missing or inconsistent metadata can prevent a download.

Completed videos go in the account’s `videos/` subfolder. A saved MP4 prevents repeat downloads. Videos are separate from the rolling image cache and have no automatic retention limit. Each file is limited to 128 MiB. The worker checks for 256 MiB of free space beyond the transfer budget. Removing the integration entry leaves the media and the corresponding `stealthcam_videos_<entry ID>.json` tracking file in the configuration directory.

## Development status

This fork is undergoing integration testing. Live verification of pagination, completion fields, video downloads and provider billing is still pending. The offline tests use synthetic data and mock network requests. Run them from the repository root with the following command.

    python -I -B -m unittest discover -s tests -v
