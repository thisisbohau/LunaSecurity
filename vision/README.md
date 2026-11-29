# Luna Vision

A small local vision service for Home Assistant. A client (Luna Alarm, an automation, the
web page) asks it to look at a camera for a few seconds. It works out whether anyone is
there, what they did and for how long, and answers over MQTT and HTTP.

Part 1 (this version): human / not human, tracking, durations, actions, carried and placed
objects, event history with snapshots, web frontend.
Part 2 (next): description model on the iGPU and learning who is who.

## What an event contains

```json
{
  "camera": "Haustür", "is_human": true, "humans": 1, "others": {"car": 1},
  "duration": 14.8, "actions": ["stopped", "entered:door", "placed:package"],
  "objects": ["package"],
  "summary": "Haustür: Person stopped (12 s, longest stop 7 s), at door, left package.",
  "tracks": [{"label": "person", "duration": 12.1, "longest_stop": 7.0, "zones": {"door": 6.5}, "...": "..."}]
}
```

Actions: `walking_through`, `walking`, `stopped`, `loitering`, `back_and_forth`,
`entered:<zone>`, `carrying:<object>`, `placed:<object>`.

## Install (Proxmox LXC)

1. Create a Debian 12/13 LXC (2 cores, **4 GB RAM**, 16 GB disk) with *nesting* enabled, and
   install Docker in it.
2. For part 2, pass the iGPU into the LXC (`/dev/dri/card1`, `/dev/dri/renderD128`). Not needed for
   part 1.
3. In the Mosquitto add-on, add a user `luna_vision` with a password.
4. Copy this folder into the LXC, then:

   ```sh
   cp config/config.example.yaml config/config.yaml   # fill in host and camera serials
   cp .env.example .env                               # put the MQTT password in
   docker compose up -d --build
   ```

5. Open `http://<lxc-ip>:8090`. The first start downloads the models (~150 MB) and takes a
   minute before "Tracker ready" and "Objects ready" turn green.

`mem_limit: 3g` in the compose file caps the service so it can't push the host into swap.
The service itself uses about 1.5 GB with both models loaded. Set `objects_model: ""` to
skip the package/tool detector and save around 0.5 GB.

## Asking it to look

**MQTT** (what Home Assistant and Luna Alarm use):

```yaml
# example: analyse the garden camera whenever eufy reports a person there
automation:
  - alias: Luna Vision – garden person
    triggers:
      - trigger: state
        entity_id: binary_sensor.garden_camera_person
        to: "on"
    actions:
      - action: mqtt.publish
        data:
          topic: luna_vision/request
          payload: '{"camera": "garden", "client": "automation"}'
```

Results arrive on `luna_vision/event` and `luna_vision/event/<camera>`. With a
`request_id` in the request, also on `luna_vision/result/<request_id>`. With discovery on,
HA gets a **Luna Vision** device with a "last event" sensor and a "human in last event"
sensor per camera.

**HTTP:**

```sh
curl -X POST "http://<lxc-ip>:8090/api/jobs?wait=true" \
     -H 'Content-Type: application/json' -d '{"camera": "entry", "duration": 15}'
```

A request for a camera that is already being analysed joins that job instead of starting a
second one, and gets the same answers.

### Adaptive mode (what Luna Alarm uses)

`{"match": "<camera serial>", "mode": "adaptive", "request_id": "..."}`:

1. **Triage** after ~2.5 s of video: a first verdict on `luna_vision/update/<request_id>`.
2. **Harmless** (`info`): it keeps watching to the normal 15 s and sends the final verdict.
3. **Suspicious** (`suspicious` / `alarm`): it keeps the stream open for up to 60 s and sends
   an update every 5 s with the movement so far, then the final verdict. A harmless event that
   turns suspicious later (someone walks to a window) switches to live updates too.

Verdicts: `none` (no person), `info`, `suspicious`, `alarm`, with `reasons` such as
"at a window", "carrying tool", "went back and forth", "stayed a long time",
"stopped outside the entry", "face possibly covered". A package left at the door counts
in favour of a delivery. Vision only grades; what happens next is up to the client.

| Endpoint | |
|---|---|
| `GET /api/health` | `ok` / `degraded` + problems (for Luna Alarm's self-check) |
| `GET /api/status` | resources, models, current job, queue |
| `POST /api/jobs` | `{camera \| source, duration?, fps?, client?, request_id?}`, `?wait=true` |
| `GET /api/events` | `?camera=&human=&limit=&before=` |
| `GET /api/events/{id}/snapshot.jpg` | annotated best frame |
| `GET /api/stream` | server-sent events: status, job, event, log |

## Clips and incidents

Every event with a person or a vehicle keeps an annotated H.264 clip
(`/api/events/<id>/clip.mp4`, purged with the event; `clips: false` turns this off).
`/api/incidents` groups events from all cameras that are less than `incident_gap` seconds
(default 90) apart into one incident with a title, the worst level of its events
(Normal / Suspicious / Danger) and its events.

When a request says what the camera reported (`context: {expect: person}`, or any request from
Luna Alarm) and Luna Vision sees nobody, the event is kept with its clip and shows up as
**Not confirmed**, with how many frames arrived and how late the first one came. This never
changes the verdict; it is there to find out whether people were missed or already gone. Luna Alarm's security log card shows these.

## Recognising people

Open an event in the frontend: every person has up to three crops from the full-resolution
stream. Pick a name (or type a new one) and press **Label**. Luna Vision then stores a face
signature (OpenCV YuNet + SFace, Apache-2.0) and a clothing signature for that person, and
names them in later events: `Haustür: David walked through (6 s)`. Without a visible face it
can still say `probably David` when the clothes match a sample from **the same day**.

- Wrong name? Open the event and press **Correct** with the right name, or **Not a known
  person**. The samples taken from that event are replaced or removed.
- The **People** card lists everyone with their samples; single samples, or a whole person,
  can be deleted there. Recent events (48 h) are re-matched after every change.
- Only labelled people are stored. Faces of unknown people are compared and forgotten; the
  crops stay with the event and are purged with it (`retention_days`).
- Recognition never changes the verdict. A known face can not disarm or soften an alarm.
- Only label members of the household who agreed to it.

The face models (about 39 MB) are downloaded to `/data/models` on first start.

## Zones

Zones are polygons in normalised coordinates (0–1, origin top left), drawn on the camera's
image. Example for a door in the lower middle of the picture:

```yaml
zones:
  - name: door
    kind: door
    polygon: [[0.40, 0.55], [0.62, 0.55], [0.62, 1.0], [0.40, 1.0]]
```

A person counts as in a zone when their feet (bottom centre of the box) are inside it.

## Development

```sh
pip install -r requirements.txt pytest httpx
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 pytest
```

The tests use a fake detector and a generated clip, so they run without the models.

Ultralytics (the detector library) is AGPL-3.0. Fine for a self-hosted service; keep that in
mind if this code is ever distributed as part of something else.
