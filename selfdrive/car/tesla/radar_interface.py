#!/usr/bin/env python3
import time
import json
from datetime import datetime, timezone
from openpilot.common.swaglog import cloudlog
from cereal import car
from opendbc.can.parser import CANParser
from openpilot.selfdrive.car.tesla.values import DBC, CAR, CAN_RADAR
from openpilot.selfdrive.car.interfaces import RadarInterfaceBase
from openpilot.selfdrive.car.modules.CFG_module import load_bool_param,load_float_param


RADAR_MSGS_A = list(range(0x310, 0x36E, 3))
RADAR_MSGS_B = list(range(0x311, 0x36F, 3))
NUM_POINTS = len(RADAR_MSGS_A)
BOSCH_MAX_DIST = 250.0  # max distance for radar
OBJECT_MIN_PROBABILITY = 50.0

def get_radar_can_parser(CP):
  # Status messages
  messages = [
    ('TeslaRadarSguInfo', 10),
    ('TeslaRadarTguInfo', 0),
    ('TeslaRadarAlertMatrix', 0),
  ]

  # Radar tracks. There are also raw point clouds available,
  # we don't use those.
  for i in range(NUM_POINTS):
    msg_id_a = RADAR_MSGS_A[i]
    msg_id_b = RADAR_MSGS_B[i]
    messages.extend([
      (msg_id_a, 8),
      (msg_id_b, 8),
    ])

  return CANParser(DBC[CP.carFingerprint]['radar'], messages, 1)

class RadarInterface(RadarInterfaceBase):
  def __init__(self, CP):
    super().__init__(CP)
    self.rcp = get_radar_can_parser(CP)
    self.updated_messages = set()
    self.track_id = 0
    self.trigger_msg = RADAR_MSGS_B[-1]
    self.radar_off_can = CP.radarUnavailable
    self.fingerprint = CP.carFingerprint
    if not self.radar_off_can:
      self.rcp = get_radar_can_parser(CP)
    self.behindNoseCone = load_bool_param("TinklaTeslaRadarBehindNosecone",False)
    self.radar_offset = load_float_param("TinklaRadarOffset",0.0)
    self.ignoreRadarSGUError = load_bool_param("TinklaTeslaRadarIgnoreSGUError",False)
    self.radarUpsideDown = load_bool_param("TinklaUseTeslaRadarUpsideDown",False)
    self.last_radar_debug_log = 0.0
    self.last_radar_fault_state = None
    self.last_radar_history_log = 0.0
    self.radar_messages_seen = set()

  def update(self, can_strings):
    if self.rcp is None or self.radar_off_can:
      return super().update(None)

    values = self.rcp.update_strings(can_strings)
    self.updated_messages.update(values)
    self.radar_messages_seen.update(values)

    # Passive radar alignment history
    now = time.monotonic()

    if now - self.last_radar_history_log >= 1.0:
      self.last_radar_history_log = now

      try:
        record = {
          "timestamp": datetime.now(timezone.utc).isoformat(),
          "monotonic": now,
          "can_valid": bool(self.rcp.can_valid),
          "sgu_received": 0x301 in self.radar_messages_seen,
          "tgu_received": 0x302 in self.radar_messages_seen,
          "alerts_received": 0x501 in self.radar_messages_seen,
          "sgu": dict(self.rcp.vl["TeslaRadarSguInfo"]),
          "tgu": dict(self.rcp.vl["TeslaRadarTguInfo"]),
          "alerts": {
            name: value
            for name, value in
            self.rcp.vl["TeslaRadarAlertMatrix"].items()
            if value != 0
          }
        }

        with open("/data/radar_history.jsonl", "a") as f:
          f.write(json.dumps(record) + "\n")

      except Exception as e:
        cloudlog.warning(f"RADAR_HISTORY_LOG: {e}")

    # Persistent radar fault diagnostics
    try:
      sgu = self.rcp.vl['TeslaRadarSguInfo']
      alerts = self.rcp.vl['TeslaRadarAlertMatrix']

      fault_state = {
        "can_valid": bool(self.rcp.can_valid),
        "SGUFail": int(sgu.get("RADC_SGUFail", 0)),
        "HWFail": int(sgu.get("RADC_HWFail", 0)),
        "SensorDirty": int(sgu.get("RADC_SensorDirty", 0)),
        "alerts": {
          name: int(value)
          for name, value in alerts.items()
          if name.startswith("RADC_a") and value != 0
        }
      }

      if fault_state != self.last_radar_fault_state:
        record = {
          "timestamp": datetime.now(timezone.utc).isoformat(),
          "monotonic": time.monotonic(),
          **fault_state
        }

        with open("/data/radar_faults.jsonl", "a") as f:
          f.write(json.dumps(record) + "\n")

        self.last_radar_fault_state = fault_state

    except Exception as e:
      cloudlog.warning(f"RADAR_FAULT_LOG: {e}")

    if self.trigger_msg not in self.updated_messages:
      return None

    ret = car.RadarData.new_message()

    # Errors
    errors = []
    sgu_info = self.rcp.vl['TeslaRadarSguInfo']
    if not self.rcp.can_valid:
      errors.append('canError')
    #ignore RADC_SGUFail on PREAP MODEL S due to retrofit
    if (
          sgu_info['RADC_HWFail'] 
          or 
          (
            sgu_info['RADC_SGUFail'] 
            and 
            self.fingerprint != CAR.PREAP_MODELS
            and 
            not (self.ignoreRadarSGUError)
          ) 
          # SensorDirty alwasy generates SGUFail... we can ignore this
          # or 
          # (
          #   sgu_info['RADC_SensorDirty']
          #   and 
          #   (
          #     self.fingerprint != CAR.PREAP_MODELS
          #     or
          #     not self.behindNoseCone
          #   )
          # )
    ):
      errors.append('fault')
    ret.errors = errors

    # Radar tracks
    for i in range(NUM_POINTS):
      msg_a = self.rcp.vl[RADAR_MSGS_A[i]]
      msg_b = self.rcp.vl[RADAR_MSGS_B[i]]

      # Make sure msg A and B are together
      if msg_a['Index'] != msg_b['Index2']:
        continue

      # Check if it's a valid track
      if not msg_a['Tracked']:
        if i in self.pts:
          del self.pts[i]
        continue

      #BB Check if it's a valid point
      if ((msg_a["LongDist"] > BOSCH_MAX_DIST) or
          (msg_a["LongDist"] <= 0) or
          (msg_a["ProbExist"] < OBJECT_MIN_PROBABILITY)):
        if i in self.pts:
          del self.pts[i]
        continue

      # New track!
      if i not in self.pts:
        self.pts[i] = car.RadarData.RadarPoint.new_message()
        self.pts[i].trackId = self.track_id
        self.track_id += 1

      # Parse track data
      self.pts[i].dRel = msg_a['LongDist']
      self.pts[i].yRel = msg_a['LatDist'] + self.radar_offset
      self.pts[i].vRel = msg_a['LongSpeed']
      self.pts[i].aRel = msg_a['LongAccel']
      self.pts[i].yvRel = msg_b['LatSpeed']
      if self.radarUpsideDown:
        self.pts[i].yRel = - self.pts[i].yRel
        self.pts[i].yvRel = - self.pts[i].yvRel
      self.pts[i].measured = bool(msg_a['Meas'])

    # Radar alignment diagnostic.
    # Once per second log the closest valid tracked object.
    now = time.monotonic()

    if now - self.last_radar_debug_log >= 1.0:
      valid_tracks = []

      for i in range(NUM_POINTS):
        msg_a = self.rcp.vl[RADAR_MSGS_A[i]]

        if not msg_a['Tracked']:
          continue

        if (
          msg_a["LongDist"] <= 0
          or msg_a["LongDist"] > BOSCH_MAX_DIST
          or msg_a["ProbExist"] < OBJECT_MIN_PROBABILITY
        ):
          continue

        valid_tracks.append((
          msg_a["LongDist"],
          msg_a["LatDist"],
          msg_a["Index"],
        ))

      if valid_tracks:
        d_rel, raw_lat, radar_index = min(valid_tracks, key=lambda x: x[0])

        corrected_lat = raw_lat + self.radar_offset

        if self.radarUpsideDown:
          corrected_lat = -corrected_lat

        cloudlog.warning(
          f"RADAR_DEBUG "
          f"index={radar_index} "
          f"d={d_rel:.2f}m "
          f"raw_lat={raw_lat:+.3f}m "
          f"offset={self.radar_offset:+.3f}m "
          f"corrected_lat={corrected_lat:+.3f}m"
        )

      self.last_radar_debug_log = now

    ret.points = list(self.pts.values())
    self.updated_messages.clear()
    return ret
