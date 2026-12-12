"use strict";
/* Sleep Compute — in-browser simulation mirroring CONTRACT.md rules.
   Synthetic devices/units, deterministic seeded RNG (seed 42), no network,
   no external resources. This is a simulation, not a real device fleet. */

var HORIZON = 240;            /* ticks; one tick = 2 minutes, 22:00 -> 06:00 */
var CHECKPOINT_INTERVAL = 10; /* steps, per CONTRACT */
var ESCALATE_BEFORE = 5;      /* ticks before deadline, per CONTRACT */
var SLEEP_COST = 0.1;         /* per work step */
var CLOUD_COST = 1.0;         /* per work step */
var N_DEVICES = 18;
var N_UNITS = 36;
var DEVICE_KINDS = ["phone", "laptop", "tablet", "desktop", "console", "watch hub"];

/* Deterministic seeded RNG (mulberry32). */
function makeRng(seed) {
  var a = seed >>> 0;
  return function () {
    a = (a + 0x6d2b79f5) >>> 0;
    var t = a;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

/* Deterministic hash-chain stand-in: same seed+steps -> same hash, so
   redundancy verification compares hashes and never trusts a device. */
function computeHash(seed, steps) {
  var h = (seed * 2654435761) >>> 0;
  for (var i = 0; i < steps; i++) {
    h = Math.imul(h ^ (h >>> 13), 0x5bd1e995) >>> 0;
    h ^= h >>> 15;
  }
  return ("0000000" + h.toString(16)).slice(-8);
}

function clockOf(tick) {
  var mins = 22 * 60 + tick * 2;
  var hh = Math.floor(mins / 60) % 24;
  var mm = mins % 60;
  return (hh < 10 ? "0" : "") + hh + ":" + (mm < 10 ? "0" : "") + mm;
}

var state = null;

function buildScenario(redundancy) {
  var rng = makeRng(42);
  var devices = [];
  for (var i = 0; i < N_DEVICES; i++) {
    var start = Math.floor(rng() * 55);
    var length = 95 + Math.floor(rng() * 110);
    var windows = [[start, Math.min(HORIZON, start + length)]];
    if (rng() < 0.35 && windows[0][1] + 25 < HORIZON) {
      var s2 = windows[0][1] + 15 + Math.floor(rng() * 20);
      windows.push([s2, Math.min(HORIZON, s2 + 40 + Math.floor(rng() * 60))]);
    }
    devices.push({
      id: "D" + (i + 1),
      kind: DEVICE_KINDS[i % DEVICE_KINDS.length],
      speed: 1 + Math.floor(rng() * 3),
      windows: windows,
      reliability: i % 6 === 5 ? 0.55 + rng() * 0.3 : 1.0,
      replica: null,
      wasSleeping: false,
      lastCheckpoint: null,
      verified: 0
    });
  }
  var units = [];
  for (var j = 0; j < N_UNITS; j++) {
    var total = 24 + Math.floor(rng() * 67);
    units.push({
      id: "U" + (j + 1),
      total: total,
      deadline: 95 + Math.floor(rng() * 140),
      seed: 1000 + j * 17,
      status: "pending", /* pending | running | done | missed */
      doneVia: "",
      replicas: [],
      results: [],       /* {hash, deviceId, countedWrong} */
      escalated: false
    });
  }
  return {
    rng: rng,
    tick: 0,
    redundancy: redundancy,
    devices: devices,
    units: units,
    playing: false,
    timer: null,
    finished: false,
    counters: {
      completed: 0, missed: 0, costSleep: 0, costCloud: 0,
      wasted: 0, migrations: 0, checkpoints: 0, escalations: 0, wrong: 0
    },
    cloudOnly: units.reduce(function (s, u) { return s + u.total * CLOUD_COST; }, 0),
    log: []
  };
}

function logEvent(msg) {
  state.log.unshift(clockOf(state.tick) + " — " + msg);
  if (state.log.length > 60) state.log.length = 60;
}

function windowAt(device, tick) {
  for (var i = 0; i < device.windows.length; i++) {
    if (tick >= device.windows[i][0] && tick < device.windows[i][1]) return device.windows[i];
  }
  return null;
}
function isSleeping(device, tick) { return windowAt(device, tick) !== null; }

function agreeingCount(unit) {
  var counts = {}, best = 0;
  unit.results.forEach(function (r) {
    counts[r.hash] = (counts[r.hash] || 0) + 1;
    if (counts[r.hash] > best) best = counts[r.hash];
  });
  return best;
}

function finishUnit(unit, via) {
  unit.status = "done";
  unit.doneVia = via;
  state.counters.completed++;
  unit.replicas.forEach(function (r) {
    if (r.device) { r.device.replica = null; r.device = null; }
  });
  unit.replicas = [];
}

/* A device wakes: checkpointed progress survives, the rest is wasted, and
   the replica becomes orphaned until it migrates to another sleeper. */
function wakeDevice(device, sudden) {
  var replica = device.replica;
  if (replica) {
    var lost = replica.progress - replica.checkpoint;
    if (sudden && lost > 0) {
      state.counters.wasted += lost;
      logEvent(device.id + " woke suddenly; " + lost + " uncheckpointed steps of " +
        replica.unit.id + " lost, resuming from checkpoint ◆ " + replica.checkpoint + ".");
    } else {
      logEvent(device.id + " woke up; " + replica.unit.id +
        " checkpointed at ◆ " + replica.checkpoint + " and will migrate.");
    }
    replica.progress = replica.checkpoint;
    replica.device = null;
    replica.migrated = true;
    device.replica = null;
  } else if (sudden) {
    logEvent(device.id + " woke suddenly (owner picked it up).");
  }
}

function assignWork() {
  var idle = state.devices.filter(function (d) {
    return isSleeping(d, state.tick) && !d.replica;
  });
  /* Prefer devices whose remaining window can plausibly finish the work. */
  idle.sort(function (a, b) {
    return (windowAt(b, state.tick)[1] - state.tick) * b.speed -
           (windowAt(a, state.tick)[1] - state.tick) * a.speed;
  });
  state.units.forEach(function (unit) {
    if (unit.status === "done" || unit.status === "missed") return;
    var needed = state.redundancy - agreeingCount(unit);
    /* Resume orphaned (migrated) replicas first. */
    unit.replicas.forEach(function (replica) {
      if (replica.device || idle.length === 0) return;
      var device = idle.shift();
      replica.device = device;
      device.replica = replica;
      if (replica.migrated) {
        replica.migrated = false;
        state.counters.migrations++;
        logEvent(unit.id + " migrated to " + device.id +
          ", resuming from checkpoint ◆ " + replica.checkpoint + ".");
      }
    });
    var active = unit.replicas.length;
    while (active < needed && idle.length > 0) {
      var dev = idle.shift();
      var replica = { unit: unit, device: dev, progress: 0, checkpoint: 0, migrated: false };
      unit.replicas.push(replica);
      dev.replica = replica;
      active++;
      unit.status = "running";
    }
  });
}

function completeReplica(device, replica) {
  var unit = replica.unit;
  var correct = state.rng() < device.reliability;
  var hash = correct ? computeHash(unit.seed, unit.total)
                     : computeHash(unit.seed + 99991, unit.total);
  unit.results.push({ hash: hash, deviceId: device.id, countedWrong: false });
  device.replica = null;
  unit.replicas = unit.replicas.filter(function (r) { return r !== replica; });

  if (state.redundancy === 1) {
    device.verified++;
    logEvent(unit.id + " finished on " + device.id +
      " and was accepted unverified (redundancy 1).");
    finishUnit(unit, "sleep, unverified");
    return;
  }
  var goodHash = computeHash(unit.seed, unit.total);
  var agree = unit.results.filter(function (r) { return r.hash === goodHash; }).length;
  var disagree = unit.results.length - agree;
  if (agree >= state.redundancy) {
    device.verified++;
    logEvent("✓ " + unit.id + " verified: " + agree + " results agree on hash " +
      goodHash + ".");
    finishUnit(unit, "sleep, verified ✓");
    return;
  }
  if (disagree > 0 && agree > 0) {
    /* Disagreement is now provable: wrong results are wasted work and the
       unit is re-executed on another device (assignWork creates replicas). */
    unit.results.forEach(function (r) {
      if (r.hash !== goodHash && !r.countedWrong) {
        r.countedWrong = true;
        state.counters.wrong++;
        state.counters.wasted += unit.total;
        logEvent("✗ " + unit.id + ": result from " + r.deviceId +
          " disagrees with the quorum hash — rejected, re-executing elsewhere.");
      }
    });
  } else {
    logEvent(unit.id + " result in from " + device.id + " (" + agree + "/" +
      state.redundancy + " agreeing so far).");
  }
}

function escalateCheck() {
  state.units.forEach(function (unit) {
    if (unit.status === "done" || unit.status === "missed") return;
    if (state.tick < unit.deadline - ESCALATE_BEFORE) return;
    var ticksLeft = Math.max(0, unit.deadline - state.tick);
    var bestProgress = 0, capacity = 0;
    unit.replicas.forEach(function (r) {
      if (r.progress > bestProgress) bestProgress = r.progress;
      if (r.device) capacity += r.device.speed * ticksLeft;
    });
    var plausible = unit.replicas.length > 0 &&
      bestProgress + capacity >= unit.total &&
      agreeingCount(unit) + unit.replicas.length >= state.redundancy;
    if (!plausible && state.tick < unit.deadline) {
      var remaining = Math.max(0, unit.total - bestProgress);
      var copies = Math.max(1, state.redundancy - agreeingCount(unit));
      state.counters.costCloud += remaining * copies * CLOUD_COST;
      state.counters.escalations++;
      unit.escalated = true;
      logEvent("☁ " + unit.id + " deadline at risk — remaining " + remaining +
        " steps escalated to the cloud so the deadline is honoured.");
      finishUnit(unit, "cloud escalation ☁");
    }
  });
}

function stepSimulation(churnPercent) {
  if (state.finished) return;
  state.tick++;

  /* Churn: a sleeping owner wakes early; the window is truncated and a
     shorter later window may follow. */
  var churnP = churnPercent * 0.0001;
  state.devices.forEach(function (device) {
    var win = windowAt(device, state.tick);
    if (win && state.rng() < churnP) {
      var remaining = win[1] - state.tick;
      win[1] = state.tick;
      if (remaining > 45 && state.tick + 30 < HORIZON) {
        device.windows.push([state.tick + 25,
          Math.min(HORIZON, state.tick + 25 + Math.floor(remaining / 2))]);
        device.windows.sort(function (a, b) { return a[0] - b[0]; });
      }
      wakeDevice(device, true);
      device.wasSleeping = false;
    }
  });

  /* Scheduled wake-ups (window ended) and sleep starts. */
  state.devices.forEach(function (device) {
    var sleeping = isSleeping(device, state.tick);
    if (device.wasSleeping && !sleeping) wakeDevice(device, false);
    if (!device.wasSleeping && sleeping) {
      logEvent(device.id + " (" + device.kind + ") fell asleep — available to compute.");
    }
    device.wasSleeping = sleeping;
  });

  assignWork();

  /* Compute one tick on every sleeping, busy device. */
  state.devices.slice().forEach(function (device) {
    var replica = device.replica;
    if (!replica || !isSleeping(device, state.tick)) return;
    var unit = replica.unit;
    var work = Math.min(device.speed, unit.total - replica.progress);
    replica.progress += work;
    state.counters.costSleep += work * SLEEP_COST;
    var crossed = Math.floor(replica.progress / CHECKPOINT_INTERVAL) *
      CHECKPOINT_INTERVAL;
    if (crossed > replica.checkpoint && replica.progress < unit.total) {
      replica.checkpoint = crossed;
      state.counters.checkpoints++;
      device.lastCheckpoint = { unit: unit.id, at: crossed, tick: state.tick };
    }
    /* Always checkpoint before the owner's wake-up deadline. */
    var win = windowAt(device, state.tick);
    if (win && win[1] === state.tick + 1 && replica.progress < unit.total &&
        replica.checkpoint < replica.progress) {
      replica.checkpoint = replica.progress;
      state.counters.checkpoints++;
      device.lastCheckpoint = { unit: unit.id, at: replica.progress, tick: state.tick };
      logEvent("◆ " + unit.id + " checkpointed at " + replica.progress + "/" +
        unit.total + " on " + device.id + " before wake-up.");
    }
    if (replica.progress >= unit.total) completeReplica(device, replica);
  });

  escalateCheck();

  /* Deadlines. */
  state.units.forEach(function (unit) {
    if ((unit.status === "pending" || unit.status === "running") &&
        state.tick >= unit.deadline) {
      unit.status = "missed";
      state.counters.missed++;
      unit.replicas.forEach(function (r) {
        if (r.device) { r.device.replica = null; r.device = null; }
      });
      unit.replicas = [];
      logEvent("✗ " + unit.id + " missed its deadline (" + clockOf(unit.deadline) + ").");
    }
  });

  var allSettled = state.units.every(function (u) {
    return u.status === "done" || u.status === "missed";
  });
  if (allSettled || state.tick >= HORIZON) {
    state.finished = true;
    stopPlaying();
    logEvent("Night over: " + state.counters.completed + " completed, " +
      state.counters.missed + " missed, " + state.counters.migrations +
      " migrations, " + state.counters.escalations + " cloud escalations.");
  }
}

/* ---------- rendering (status in words, not colour alone) ---------- */

function el(id) { return document.getElementById(id); }

function render() {
  var c = state.counters;
  el("tick-display").textContent = clockOf(state.tick);
  el("tick-count").textContent = "(tick " + state.tick + " of " + HORIZON + ")";
  el("count-completed").textContent = c.completed + " / " + N_UNITS;
  el("count-missed").textContent = c.missed;
  var totalCost = c.costSleep + c.costCloud;
  el("count-cost").textContent = totalCost.toFixed(1);
  el("count-cloud-only").textContent = state.cloudOnly.toFixed(0);
  el("count-wasted").textContent = c.wasted;
  el("count-migrations").textContent = c.migrations;
  el("count-checkpoints").textContent = c.checkpoints;
  el("count-escalations").textContent = c.escalations;
  el("count-wrong").textContent = c.wrong;
  var diff = state.cloudOnly > 0
    ? Math.round((1 - totalCost / state.cloudOnly) * 100) : 0;
  var diffText = diff >= 0
    ? diff + "% below cloud-only so far"
    : Math.abs(diff) + "% ABOVE cloud-only so far (redundancy + churn can erase the saving)";
  el("cost-summary").textContent =
    "Cost so far " + totalCost.toFixed(1) + " (sleep " + c.costSleep.toFixed(1) +
    " at 0.1/step + cloud " + c.costCloud.toFixed(1) + " at 1.0/step) versus " +
    state.cloudOnly.toFixed(0) + " cloud-only for all work — " + diffText +
    ", in this simulation.";

  el("device-grid").innerHTML = state.devices.map(function (d) {
    var win = windowAt(d, state.tick);
    var status, cls;
    if (win && d.replica) { status = "☾ Asleep — computing"; cls = "asleep-computing"; }
    else if (win) { status = "☾ Asleep — idle"; cls = "asleep-idle"; }
    else { status = "☀ Awake — not computing"; cls = "awake"; }
    var windowText = d.windows.map(function (w) {
      return clockOf(w[0]) + "–" + clockOf(w[1]);
    }).join(", ");
    var work = "<p>No work unit assigned.</p>";
    if (d.replica) {
      var u = d.replica.unit;
      var pct = Math.round((d.replica.progress / u.total) * 100);
      work = "<p>Computing <strong>" + u.id + "</strong>: " + d.replica.progress +
        "/" + u.total + " steps, checkpoint ◆ " + d.replica.checkpoint +
        ", deadline " + clockOf(u.deadline) + ".</p>" +
        '<div class="progress" role="img" aria-label="' + u.id + " " + pct +
        '% complete"><div class="progress-bar" style="width:' + pct + '%"></div></div>';
    }
    var marks = "";
    if (d.lastCheckpoint) {
      marks += "<p>◆ Last checkpoint: " + d.lastCheckpoint.unit + " at " +
        d.lastCheckpoint.at + " steps (" + clockOf(d.lastCheckpoint.tick) + ").</p>";
    }
    if (d.verified > 0) {
      marks += '<p class="verified">✓ Verified results delivered: ' + d.verified + ".</p>";
    }
    return '<article class="device ' + cls + '"><h3>' + d.id + " · " + d.kind +
      '</h3><p class="status">' + status + "</p><p>Sleep window(s): " + windowText +
      " · speed " + d.speed + " steps/tick" +
      (d.reliability < 1 ? " · reliability " + d.reliability.toFixed(2) + " (faulty results possible)" : "") +
      "</p>" + work + marks + "</article>";
  }).join("");

  var byStatus = { pending: 0, running: 0, done: 0, missed: 0 };
  state.units.forEach(function (u) { byStatus[u.status]++; });
  el("unit-summary").textContent = N_UNITS + " units: " + byStatus.done +
    " done, " + byStatus.running + " running, " + byStatus.pending +
    " pending, " + byStatus.missed + " missed.";
  el("unit-list").innerHTML = state.units.map(function (u) {
    var detail;
    if (u.status === "done") detail = "done via " + u.doneVia;
    else if (u.status === "missed") detail = "missed deadline";
    else if (u.replicas.length) {
      detail = u.replicas.map(function (r) {
        return (r.device ? r.device.id : "migrating") + " " + r.progress + "/" +
          u.total + " ◆" + r.checkpoint;
      }).join("; ");
    } else detail = "waiting for a sleeping device";
    return "<li><strong>" + u.id + "</strong> (" + u.total + " steps, deadline " +
      clockOf(u.deadline) + "): " + u.status + " — " + detail + "</li>";
  }).join("");

  el("event-log").innerHTML = state.log.slice(0, 30).map(function (line) {
    return "<li>" + line + "</li>";
  }).join("");
}

function announce(msg) { el("sim-status").textContent = msg; }

function stopPlaying() {
  if (state && state.timer) { clearInterval(state.timer); state.timer = null; }
  if (state) state.playing = false;
  var btn = el("play-pause");
  btn.innerHTML = "▶ Play";
  btn.setAttribute("aria-pressed", "false");
}

function resetSimulation(announceMsg) {
  stopPlaying();
  var redundancy = parseInt(el("redundancy").value, 10) || 2;
  state = buildScenario(redundancy);
  state.devices.forEach(function (d) { d.wasSleeping = isSleeping(d, 0); });
  logEvent("Simulation reset with seed 42, redundancy " + redundancy +
    ". Synthetic scenario — not a real device fleet.");
  render();
  announce(announceMsg || "Simulation ready. Press Play or Step.");
}

function init() {
  var reduced = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  if (reduced) el("motion-note").hidden = false;

  el("play-pause").addEventListener("click", function () {
    if (state.playing) {
      stopPlaying();
      announce("Paused at " + clockOf(state.tick) + " (tick " + state.tick + ").");
      return;
    }
    if (state.finished) resetSimulation();
    state.playing = true;
    this.innerHTML = "⏸ Pause";
    this.setAttribute("aria-pressed", "true");
    announce("Playing — devices are dreaming computations.");
    state.timer = setInterval(function () {
      stepSimulation(parseInt(el("churn").value, 10) || 0);
      render();
      if (state.finished) {
        announce("Night over: " + state.counters.completed + " of " + N_UNITS +
          " units completed, " + state.counters.missed + " missed.");
      }
    }, 140);
  });
  el("step").addEventListener("click", function () {
    stopPlaying();
    if (state.finished) { announce("Night is over. Reset to run it again."); return; }
    stepSimulation(parseInt(el("churn").value, 10) || 0);
    render();
    announce("Stepped to " + clockOf(state.tick) + " (tick " + state.tick + "): " +
      state.counters.completed + " completed, " + state.counters.migrations +
      " migrations so far.");
  });
  el("reset").addEventListener("click", function () {
    resetSimulation("Simulation reset to 22:00 with seed 42. Press Play or Step.");
  });
  el("churn").addEventListener("input", function () {
    el("churn-value").textContent = this.value + "%";
  });
  el("redundancy").addEventListener("change", function () {
    resetSimulation("Redundancy set to " + this.value +
      "; simulation reset with seed 42 so runs stay comparable.");
  });

  resetSimulation();
  /* Loading state first, then reveal the ready simulation. */
  el("loading").hidden = true;
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", init);
} else {
  init();
}
