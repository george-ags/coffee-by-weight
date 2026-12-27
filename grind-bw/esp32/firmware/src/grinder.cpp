// grinder.cpp
#include "grinder.h"
#include "config.h"
#include <scale.h>
#include <Preferences.h>
#include "logger.h"

Grinder g_grinder;
static Preferences s_prefs;

static float clampf(float v, float lo, float hi) { return v < lo ? lo : (v > hi ? hi : v); }

void Grinder::begin() {
  // Motor safe-low BEFORE anything else can run it.
  pinMode(MOTOR_PIN, OUTPUT);
  motor(false);

  s_prefs.begin("grindbw", false);
  _target     = clampf(s_prefs.getFloat("target", TARGET_DEFAULT_G), TARGET_MIN_G, TARGET_MAX_G);
  _targetTime = clampf(s_prefs.getFloat("ttime",  TIME_DEFAULT_S),   TIME_MIN_S,   TIME_MAX_S);
  _mode       = (s_prefs.getUChar("mode", 0) == 1) ? GrindMode::TIME : GrindMode::WEIGHT;
  _approach   = (s_prefs.getUChar("appr", 0) == 1) ? ApproachMode::LEARN : ApproachMode::PULSE;
  _learnedOffset = clampf(s_prefs.getFloat("loff", LEARN_STOP_OFFSET_G),
                          LEARN_OFFSET_MIN_G, LEARN_OFFSET_MAX_G);
}

void Grinder::motor(bool on) {
#if MOTOR_ACTIVE_HIGH
  digitalWrite(MOTOR_PIN, on ? HIGH : LOW);
#else
  digitalWrite(MOTOR_PIN, on ? LOW : HIGH);
#endif
}

void Grinder::persist() {
  s_prefs.putFloat("target", _target);
  s_prefs.putFloat("ttime",  _targetTime);
  s_prefs.putUChar("mode",   _mode == GrindMode::TIME ? 1 : 0);
  s_prefs.putUChar("appr",   _approach == ApproachMode::LEARN ? 1 : 0);
}

void Grinder::setMode(GrindMode m) {
  if (_state != GrindState::IDLE) return;      // don't switch mid-grind
  _mode = m;
  persist();
}

void Grinder::setApproach(ApproachMode a) {
  if (_state != GrindState::IDLE) return;      // don't switch mid-grind
  _approach = a;
  persist();
}

void Grinder::adjustTarget(int dir) {
  if (_state != GrindState::IDLE) return;      // don't move target mid-grind
  if (_mode == GrindMode::WEIGHT) {
    _target = clampf(_target + dir * TARGET_STEP_G, TARGET_MIN_G, TARGET_MAX_G);
    _target = roundf(_target / TARGET_STEP_G) * TARGET_STEP_G;
  } else {
    _targetTime = clampf(_targetTime + dir * TIME_STEP_S, TIME_MIN_S, TIME_MAX_S);
    _targetTime = roundf(_targetTime / TIME_STEP_S) * TIME_STEP_S;
  }
  persist();
}

void Grinder::start() {
  if (_state != GrindState::IDLE) return;
  _timedOut    = false;
  _scaleFault  = false;
  _finalWeight = 0;
  _pulseCount  = 0;
  _lastGain    = 0;
  _prePulseW   = 0;

  if (_mode == GrindMode::TIME) {
    // Pure timer — no scale required, no tare.
    _startMs = millis();
    _state   = GrindState::GRINDING;
    motor(true);
    applog("[grind] timed grind for %.1f s\n", _targetTime);
  } else {
    if (!g_scale.connected) {                  // weight mode needs a scale
      applog("[grind] start ignored: scale not connected");
      return;
    }
    if (g_scale.weightMs == 0) {               // linked, but nothing received yet
      applog("[grind] start ignored: no weight from the scale yet");
      return;
    }
    g_scale.tare();                            // count only the dose
    _tareMs = millis();
    _state  = GrindState::TARING;              // motor stays OFF until tare settles
    motor(false);
    applog("[grind] tare; waiting %d ms before motor\n", PRE_GRIND_TARE_MS);
  }
}

void Grinder::stop() {
  motor(false);
  if (_state != GrindState::IDLE && _state != GrindState::DONE) {
    applog("[grind] aborted by user");
    _state = GrindState::IDLE;
  }
}

float Grinder::elapsed() const {
  if (_state == GrindState::GRINDING || _state == GrindState::SETTLING ||
      _state == GrindState::PULSING)
    return (millis() - _startMs) / 1000.0f;
  return 0.0f;
}

void Grinder::beginSettle(float weight) {
  motor(false);
  _settleStartMs = millis();
  _stableRefW    = weight;
  _stableSinceMs = millis();
  _state         = GrindState::SETTLING;
}

void Grinder::finish(float weight, bool timedOut) {
  motor(false);
  if (_mode == GrindMode::TIME)
    applog("[grind] done (time) %.1f s, scale %.2f g", elapsed(), weight);
  else
    applog("[grind] done %.2f g (target %.1f, err %+.2f) in %.1f s, %d pulses%s",
           weight, _target, weight - _target, elapsed(), _pulseCount,
           timedOut ? ", TIMED OUT" : "");
  _finalWeight = weight;
  _timedOut    = timedOut;
  _doneMs      = millis();
  _state       = GrindState::DONE;
}

void Grinder::update(float weight, bool scaleConnected, uint32_t weightMs) {
  // Global safety for any phase with the motor potentially running.
  bool active = (_state == GrindState::GRINDING ||
                 _state == GrindState::SETTLING ||
                 _state == GrindState::PULSING);
  if (active) {
    if (_mode == GrindMode::WEIGHT && !scaleConnected) {   // weight mode can't run blind
      motor(false);
      applog("[grind] SCALE LOST - emergency stop");
      _scaleFault = true;
      _state = GrindState::IDLE;
      return;
    }
    if (_mode == GrindMode::WEIGHT) {
      // Link up but no readings: `weight` is frozen, so the target would never
      // be reached. Counted from motor start at the earliest, so a reading that
      // was already old when the motor came on gets the full allowance.
      uint32_t now   = millis();
      uint32_t age   = now - weightMs;
      uint32_t sinceStart = now - _startMs;
      uint32_t quiet = age < sinceStart ? age : sinceStart;
      if (quiet >= (uint32_t)SCALE_STALE_MS) {
        motor(false);
        applog("[grind] NO SCALE DATA for %lu ms - emergency stop at %.2f g",
               (unsigned long)quiet, weight);
        _scaleFault = true;
        _state = GrindState::IDLE;
        return;
      }
    }
    if ((millis() - _startMs) >= (uint32_t)(MAX_GRIND_SECONDS * 1000)) {
      applog("[grind] TIMEOUT");
      finish(weight, true);
      return;
    }
  }

  switch (_state) {
    case GrindState::TARING:
      motor(false);
      if (!scaleConnected) {
        applog("[grind] scale lost while taring - cancelled");
        _scaleFault = true;
        _state = GrindState::IDLE;
        return;
      }
      if (millis() - _tareMs >= (uint32_t)PRE_GRIND_TARE_MS) {
        _startMs = millis();
        _state   = GrindState::GRINDING;
        motor(true);
        applog("[grind] start target=%.1f, coarse cut at %.1f\n",
                      _target, _target - APPROACH_MARGIN_G);
      }
      break;

    case GrindState::GRINDING:
      if (_mode == GrindMode::TIME) {
        if ((millis() - _startMs) >= (uint32_t)(_targetTime * 1000.0f)) {
          applog("[grind] timed grind complete (%.1f s)\n", _targetTime);
          finish(weight, false);
        }
      } else if (_approach == ApproachMode::LEARN) {
        // Single-shot: run until the scale reads the learned offset below target,
        // then cut and let it settle. No pulsing — the settle result trains the
        // offset for next time.
        if (weight >= _target - _learnedOffset) {
          applog("[grind] learn cut at %.2f g (target %.1f, offset %.2f)\n",
                        weight, _target, _learnedOffset);
          beginSettle(weight);
        }
      } else {
        // Coarse (pulse approach): run until APPROACH_MARGIN_G before target,
        // then let it settle and pulse up.
        if (weight >= _target - APPROACH_MARGIN_G) {
          applog("[grind] coarse cut at %.2f g\n", weight);
          beginSettle(weight);
        }
      }
      break;

    case GrindState::SETTLING: {
      uint32_t now = millis();
      if (fabsf(weight - _stableRefW) > SETTLE_STABLE_DELTA_G) {
        _stableRefW = weight;
        _stableSinceMs = now;
      }
      bool minWaited = (now - _settleStartMs) >= (uint32_t)PULSE_SETTLE_MIN_MS;
      bool stable    = (now - _stableSinceMs) >= (uint32_t)SETTLE_STABLE_HOLD_MS;
      bool capped    = (now - _settleStartMs) >= (uint32_t)SETTLE_MAX_MS;
      if (minWaited && (stable || capped)) {
        if (_approach == ApproachMode::LEARN) {
          // Single-shot has settled: compare to target and shift the cut offset
          // toward the error so next time lands closer. A timeout never reaches
          // here (it finishes directly), so a bad grind can't corrupt the offset.
          float err = weight - _target;                 // + = overshoot
          if (fabsf(err) > LEARN_DEADBAND_G) {
            _learnedOffset += LEARN_RATE * err;          // overshoot -> cut earlier
            if (_learnedOffset < LEARN_OFFSET_MIN_G) _learnedOffset = LEARN_OFFSET_MIN_G;
            if (_learnedOffset > LEARN_OFFSET_MAX_G) _learnedOffset = LEARN_OFFSET_MAX_G;
            s_prefs.putFloat("loff", _learnedOffset);
            applog("[grind] learn: got %.2f g (err %+.2f) -> offset now %.2f g\n",
                          weight, err, _learnedOffset);
          } else {
            applog("[grind] learn: got %.2f g (err %+.2f, within deadband)\n",
                          weight, err);
          }
          finish(weight, false);
          break;
        }

        // ---- pulse approach (unchanged) ----
        // What did the pulse we just finished actually add?
        if (_pulseCount > 0) _lastGain = weight - _prePulseW;
        float remaining = _target - weight;

        if (weight >= _target - TARGET_EPSILON_G) {
          applog("[grind] target reached: %.2f g\n", weight);
          finish(weight, false);
        } else if (_lastGain > 0.01f && remaining < 0.5f * _lastGain) {
          // Another pulse would overshoot by more than stopping here undershoots.
          applog("[grind] stop short: %.2f g (last pulse +%.2f g)\n", weight, _lastGain);
          finish(weight, false);
        } else if (_pulseCount >= MAX_FINE_PULSES) {
          applog("[grind] pulse cap at %.2f g\n", weight);
          finish(weight, false);
        } else {
          // Taper the burst to the remaining deficit so the endgame is gentle.
          uint32_t pms = (uint32_t)(remaining * PULSE_MS_PER_G);
          if (pms < (uint32_t)PULSE_MIN_MS) pms = (uint32_t)PULSE_MIN_MS;
          if (pms > (uint32_t)PULSE_MS)     pms = (uint32_t)PULSE_MS;
          _pulseMs      = pms;
          _prePulseW    = weight;
          _pulseCount++;
          _pulseStartMs = now;
          _state        = GrindState::PULSING;
          motor(true);
          applog("[grind] pulse %d at %.2f g (-%.2f to go, %lu ms)\n",
                        _pulseCount, weight, remaining, (unsigned long)_pulseMs);
        }
      }
      break;
    }

    case GrindState::PULSING:
      if (millis() - _pulseStartMs >= _pulseMs) {
        motor(false);
        beginSettle(weight);
      }
      break;

    case GrindState::DONE:
      motor(false);
      if (millis() - _doneMs >= (uint32_t)DONE_HOLD_MS) {
        applog("[grind] idle");
        _state = GrindState::IDLE;
      }
      break;

    case GrindState::IDLE:
    default:
      motor(false);
      break;
  }
}