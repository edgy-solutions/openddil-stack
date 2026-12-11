# edge_input

JSON messages `edge_check.py` produces to `ingress-dis-raw`, one per branch of
the switch in `openddil-base-connect.yaml`. `@PHASE@` (base or next) and `@NOW@`
(an RFC 3339 UTC time) are filled in when the message is sent, so the two phases
never share an id.

Written against the runtime bundle's demo files at the openddil-demo repo's
master (the bundle image itself was not opened when these were written; compare
with `BUNDLE_IMAGE` when it moves):

- `openddil-base-connect.yaml`: the top switch and the output switch.
- `dynamic-mappings/dis-event-report.yaml`, `dis-effector.yaml`,
  `dis-munition-track.yaml`, `sim-dis-mapping.yaml`, `declared-label.yaml`.

| File | Branch | Lands in |
| --- | --- | --- |
| `fire.json` | effector (`fire`) | topic `effector-events`, table `effector_launch` |
| `resupply_received.json` | effector (`resupply_received`) | topic `effector-events`, table `effector_resupply` |
| `munition_track.json` | track arm (entity kind 2) | topic `munition-tracks`, table `munition_track` |
| `entity_state.json` | default arm (entity kind 1, force 1) | topic `raw-sensor-stream` (protobuf; the projector config here does not read it) |
| `event_report.json` | `event_report` | nothing: dropped as unconfigured, counted |

The fire and the track share a munition id, so the track gets its launcher and
labels from the Fire row whichever arrives first. The projector's handlers were
read at projector commit e340f43 (`handlers/effector_launch.py`,
`handlers/munition_track.py`).
