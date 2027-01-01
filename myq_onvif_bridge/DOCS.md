# myQ ONVIF Bridge

Presents Home Assistant cameras to UniFi Protect as third-party ONVIF cameras.
It was written for myQ garage cameras, but should work for any camera entity
that can stream H.264 video.

## Before you start

- Home Assistant OS or Supervised, connected to your network by **cable**. The
  separate addresses do not work over Wi-Fi.
- For myQ cameras: the
  [MyQ integration](https://github.com/bvdcode/home-assistant-myq), with live
  view working in Home Assistant. Only cameras whose `camera_serial_prefix`
  attribute is `TC` support live video. To keep the video on your network, turn
  on **Keep live video and audio on the local network** in its settings.
- One free IP address per camera, in the same network as Home Assistant and
  **outside your router's DHCP range**.
- Home Assistant in a virtual machine: the virtual switch must allow several
  MAC addresses on one port (often called promiscuous mode or MAC spoofing).

## Setup

1. Choose a **username** and **password** for Protect to log in with. Make up a
   new password; do not reuse your myQ one.
2. Add your cameras:

   ```yaml
   - name: Garage Left
     entity_id: camera.garage_left
     ip_address: 192.168.1.21
   - name: Garage Right
     entity_id: camera.garage_right
     ip_address: 192.168.1.22
   ```

3. Start the add-on. With log level `info`, the log shows
   `video is running` for each camera after a short while.
4. In UniFi Protect, allow third-party cameras, then use **Advanced Adoption**
   with the camera's IP address and the username and password from step 1.
   Repeat for each camera.
5. Turn on **Watchdog** for the add-on, so that Home Assistant restarts it if
   it ever stops.

If Protect is in a different network, allow it to reach the cameras' addresses
on TCP ports 80 and 554.

## Sound

The MyQ integration offers sound through a second entity that is switched off at
first. It calls this experimental.

1. In Home Assistant, open the opener's device page, expand the disabled
   entities and enable **Camera with audio**. Check that its live view has
   sound.
2. Add that entity's ID to the camera in this add-on. Leave `entity_id` as it is, because the
   camera's MAC address and stream address depend on it:

   ```yaml
   - name: Garage Left
     entity_id: camera.garage_left
     audio_entity_id: camera.garage_left_camera_with_audio
     ip_address: 192.168.1.21
   ```

3. Restart the add-on. If Protect had already adopted the camera and stays
   silent, remove the camera there and adopt it again: Protect may only look for
   sound during adoption.

If the stream with sound keeps failing, the add-on carries on without sound and
tries the sound again after an hour.

Recording sound may need the consent of the people who are recorded. Check the
rules where you live.

## Options

| Option | Meaning |
|---|---|
| `username`, `password` | Login for Protect. At least 8 characters: letters, digits and `!$()*+.;<=>[]^_-{}@#&`. |
| `cameras` › `name` | Name shown in Protect. |
| `cameras` › `entity_id` | The Home Assistant camera, such as `camera.garage_left`. |
| `cameras` › `audio_entity_id` | Optional. The entity whose stream has sound. See [Sound](#sound). |
| `cameras` › `ip_address` | Free address for this camera. |
| `cameras` › `mac_address` | Optional. By default a MAC address is generated once and kept. |
| `cameras` › `width`, `height`, `fps` | Optional. What Protect is told about the video. Default 1280 × 720 at 20 fps. |
| `interface` | Optional. The host's network interface, if the automatic choice is wrong. |
| `log_level` | `warning` logs problems only. `info` adds status lines. |

## Permissions

Giving each camera its own address takes more access than most add-ons need:

| Permission | Why |
|---|---|
| Host network | The camera interfaces are attached to the host's network port. |
| `NET_ADMIN` | Creates those interfaces. |
| `SYS_ADMIN` | Keeps them in separate network namespaces, away from the host's own network settings. |
| Home Assistant API | Requests the video streams and snapshots. |

`SYS_ADMIN` is a powerful permission. The add-on uses it for the few seconds it
takes to set up the network. It then gives up root and all capabilities for
good, before it accepts any connection. The host's own network settings are not
changed, and the camera interfaces disappear when the add-on stops.

The Home Assistant API cannot be limited to cameras. Any add-on that has this
permission can use the rest of the API too.

## Limits

- **Not cloud-free.** The MyQ integration needs myQ's cloud to start a stream
  and to keep it running. No internet means no video.
- **One session per camera.** Opening the camera in the myQ app can interrupt
  the recording.
- **Always streaming.** The add-on keeps the stream open so that Protect can
  record continuously, so the cameras use Wi-Fi all the time. Do not use it
  with battery-powered cameras.
- **Delay.** Video reaches Protect several seconds late.
- **Sound is optional and one-way.** See [Sound](#sound).
- After an interruption the add-on waits 5 seconds before it tries again, and
  up to 2 minutes if the camera stays away.

## Troubleshooting

- **"already used by another device"**: pick another free IP address.
- **"no video"**: check that the camera's live view works in Home Assistant.
- **Protect cannot find the camera**: from another computer, not from Home
  Assistant itself, open `http://<camera-ip>/snapshot.jpg`. You should be asked
  for the login. Home Assistant's own host cannot reach these addresses; that is
  how macvlan interfaces work.
- **"the client's clock is off"**: check the time on Home Assistant and on the
  UniFi console.
