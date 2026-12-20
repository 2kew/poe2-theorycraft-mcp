# Testing a build against actual play

## Ask the agent for a fight

> Take this build and compare a lone boss with five packs. I can attack for one second in four on the boss. Use the mana flask I have equipped. Show how many times I drink, time lost waiting for mana, and how the answer changes without a flask. Tell me which inputs you had to assume.

Use `simulate_encounter` with a live PoB2 `build_id`. The tool measures the main skill on a temporary copy. The following scenario is a **hypothetical** single boss.

```json
{
  "build_id": "example",
  "scenario": {
    "kind": "boss", "target_life": 50000, "seconds": 45,
    "active_seconds": 1, "period_seconds": 4,
    "incoming_hit": 800, "incoming_interval": 3,
    "dodge_chance": 0.65, "dodge_seconds": 0.6
  },
  "trials": 50, "seed": 7, "trace_limit": 30
}
```

Time starts at first action opportunity. The example gives the player one second to act, followed by three seconds moving, on a repeating four-second schedule. Incoming hits are raw physical damage. Omit them for a pure damage and resource test. That test tells you nothing about surviving the boss. Specify the enemy life independently. Do not backsolve life from the very kill time being tested.

PoB2's physical maximum hit already includes usable Runic Ward. The simulator scales raw hits linearly against the full pool and spends energy shield first, then life down to one, then Ward, then the last life point. This approximates mitigation at other hit sizes. Ward starts full and regenerates at the measured rate between hits. A bypass modifier removes its protection. Life costs and negative net life regeneration are treated as life loss. The model cannot distinguish incoming damage over time from other sources of negative regeneration. On builds with usable Ward, the forecast reports mean damage absorbed, recovery and remaining Ward in `ward_damage_taken`, `ward_regen_gained` and `end_ward`.

| Kind | PoB2 enemy | Limit in seconds | Default opportunity |
| --- | --- | ---: | --- |
| mapping | Normal | 60 | continuous, five packs with 1.5 seconds between packs |
| rare | Normal | 15 | 3 seconds in 4 |
| boss | Boss | 45 | 3 seconds in 4 |
| pinnacle | Pinnacle | 120 | 2 seconds in 4 |
| emergency | Boss | 10 | 1 second in 4 |

The presets are editable assumptions. Mapping treats each pack as one target with `target_life` and credits `kills_per_pack` kills on clear. To compare six weak enemies hit simultaneously against six fought in sequence you would need different effective pack life. Geometry, monster AI, individual rare modifiers and server timing are outside this model.

### Starting life and mana

Set `start_life` and `start_mana` to the points shown when the player first has control. For example, a character at 40 of 50 life and 48 of 48 mana can use `"start_life": 40` and omit mana. Omitted or null pools start full. Life must be at least 0.000001 to stay visible at the simulator’s reporting precision. Mana can be zero. Neither can exceed the measured maximum.

The simulator applies these values once, before checking whether to drink a flask. Each comparison starts with the same values. Recovery, pack changes and phase breaks follow the normal timeline. Maximum pools, incoming hit scaling, starting flask charges, Energy Shield and Ward stay unchanged. The `start_resources` summary shows the initial amounts and maxima. Set a positive `trace_limit` to see the first trace event.

### A specific campaign target

PoB2's presets assume a level that follows the character and endgame-style defences: the Boss preset gives 30% Fire, Cold and Lightning resistance. A real campaign enemy can differ a lot. The example below assumes a level 1 boss with 3 armour and zero elemental and Chaos resistance. For `boss`, `rare`, `mapping` and `emergency`, add `enemy_defences` with the enemy's `level` (required, 1 to 85) and any of `armour`, `evasion`, `fire_resist`, `cold_resist`, `lightning_resist` and `chaos_resist` you actually know. Values are whole numbers. Armour and evasion range from 0 to 10,000,000 and resistances from -100 to 75. A literal `0` is applied as zero. Pinnacle and uber fights keep PoB2's own presets.

```json
{"kind": "boss", "target_life": 450, "enemy_defences": {"level": 1, "armour": 3, "fire_resist": 0, "cold_resist": 0, "lightning_resist": 0, "chaos_resist": 0}}
```

Leave out, or set to `null`, any value you do not know. An omitted evasion means unknown, not zero. It keeps PoB2's value for that level and category, and the forecast warns which values were assumed. A value saved on the build itself is kept and labelled `saved`. The settings apply only to the disposable measurement copy, so every stat set, curse, Sigil, Viper's Bite and comparison is measured against the same target. The build you passed in is never changed. The category stays PoB2's Boss or Normal, with its other effects such as reduced curse effect on bosses.

The tool does not trust its own echo of these settings. It reads back the Configuration values PoB2 actually applied to the calculated enemy, before and after measuring. If a value is missing, differs, or has been doubled, nothing is forecast. `enemy_target` reports each field's `base`, its `source` (`scenario`, `saved` or `pob2_default`), PoB2's value `after_enemy_modifiers` (player curses or exposure included, penetration not) and any build `override`. This snapshot includes enabled hand-cast curses even when the scenario turns casting off. The simulation uses the uncursed damage until the curse takes effect. If a player or party member supplies their own resistance in place of the enemy’s, the forecast refuses the target. PoB2 applies your penetration and resistance reduction to the base you supply. Never lower the base yourself to account for them, or they count twice. These numbers are your description of the enemy, not datamined monster stats.

### Boss phases and Uber encounters

For an Uber fight set `kind` to `pinnacle` and `uber` to `true`. PoB2 applies its Uber damage reduction. Enter raw life to avoid counting the reduction twice. Confirm the boss, difficulty, patch and modifiers independently. The preset alone cannot identify a specific boss.

A hypothetical two-phase encounter might use the following scenario.

```json
{
  "kind": "pinnacle", "uber": true, "seconds": 90,
  "target_life": 200000,
  "phases": [{"life": 90000, "pause_after": 5}, {"life": 110000}]
}
```

Boss and pinnacle encounters accept two to eight life bars. Their life must add up to `target_life`. A phase break discards overkill and clears effects on the target, including ongoing burns. Only the final phase awards a kill. During the pause, player recovery, flask timers, degeneration and cooldowns continue. No attacks land on either side. DPS and the time limit include pauses. Set `trace_limit` above zero to inspect individual phase timings in `example.phases`. Use this model only for transitions that behave like fresh targets. It cannot describe a boss that retains debuffs through invulnerability.

### Incinerate

The default assumes a player starts with full fuel. Set `start_fuel_seconds` to test another starting amount. PoB2 supplies gem stats including effective quality. Mana spent casting a simulated curse or Sigil of Power can refill fuel. A free cast adds none. Each pulse costs its duration in fuel, paid at the start even if the target dies mid-pulse. A fresh channel needs both the minimum starting amount and enough fuel and time for the shortest channel rounded up to whole pulses.

With the local game text, keyword, PoB2 calculation and Ignite chance checks satisfied, the model applies Compounding Ignite at the interval in the extracted text. The first application is one interval after the start. Damage uses PoB2’s average unmitigated damage per application multiplied by the target effect and divided by Ignite duration. The simulator refuses separate Ignite stacks. It resets the saved channelling time on a copy and samples whole-second damage changes through the usable fuel range. Each application replaces the previous Ignite of that channel. On restart the count resets and the strongest lingering Ignite deals damage. Casting speed affects channel pulses separately. This assumes every application ignites, which may overstate opening damage. Without the supporting data the result warns and uses a single refreshing Ignite. Fire Infusion, Ignited Ground and other manual mana spenders remain outside the model. Check `prediction.fuel_wait_seconds` to see how much available attack time the player lost to insufficient fuel.

### Viper Strike

This forecasts repeated direct stabs in melee range. Each press rolls hit and poison chance separately for each hand. Both hands deal their direct damage together. The main hand applies poison first. Only the first successful application against an unpoisoned target receives the opening bonus. Each poison continues during movement and expires on its own clock. Only the strongest poisons up to the measured stack limit contribute damage.

PoB2 supplies the opening and subsequent poison magnitudes. The profile checks the per-hand damage ranges against PoB2 and samples a uniform roll within the normal or critical range for each poison. Direct hits use their average damage on landing. The simulator reports mean applications, openings, peak stacks and poison damage in `prediction.poison`. A long break can let every poison expire and restore the opening bonus.

With Escalating Toxins the simulator starts with no recent applications, overriding the saved PoB2 count. It measures duration at each count from zero to ten and checks that counts ten and eleven give the same duration. Every successful poison uses the number of prior applications less than four seconds old, including the earlier hand of the same stab. This ordering is an assumption. The count follows the player between targets and ages during movement, travel and boss pauses. Each poison keeps its original expiry even if a later poison wears off sooner. Set `trace_limit` above zero to inspect `example.poison.applications_by_recent_count` in the example trial.

Direct callers supplying `poison.durations_by_recent_count` must pass eleven durations between 0.01 and 3,600 seconds, with the first entry equal to `poison.seconds`. Omit the table for fixed durations.

#### Optional Viper’s Bite

Set `"bite_after_stabs": 3` in the scenario to try a separately equipped [Viper’s Bite](https://poe2db.tw/us/Vipers_Bite) after three completed Viper Strike presses. Zero (the default) keeps the original stab rotation. A positive count from 1 to 10,000 requires a single enabled Bite group on the same weapons. The simulator reads the Strike stat set from PoB2 on a disposable copy, pays for its own attack time and costs, and checks hit chance for each hand. It rejects a Strike that itself inflicts poison or requires a conditional use such as a combo finisher.

The [Necrotic Poison rule](https://poe2db.tw/us/Necrotic_Poison) removes the ordinary stack limit for converted poisons. Use `"bite_conversion": "all"` (default) to convert every unexpired regular application on a landed Bite, including weaker applications outside the damage cap. Use `"strongest"` to convert only those currently dealing damage. The two interpretations test how much this unresolved detail matters. Converted poisons retain their damage roll, regain their original duration and expire independently. Neither rule refreshes older Necrotic Poisons or counts conversion as a new application for Escalating Toxins.

Inspect `prediction.bite` for mean completed uses, missed attacks, converted stacks, peak Necrotic stacks and damage from those stacks. Necrotic damage is part of the poison total. In the example, Bite time appears in `builder_action_seconds` and direct stabs in `main_action_seconds`. Bite keeps weaker applications available for conversion. Forecasts reject trials that exceed the storage limit of 512 regular or 512 Necrotic Poison entries at once. With comparisons enabled, `alternatives.without_bite` repeats the encounter with direct stabs alone. The simulation omits the serpent’s two hits and extra poisons because it cannot establish the target’s ailment threshold and whether both effects connect. Plague Bearer releases are also excluded. A fitted attack count or stack rule from a known recording is development evidence only.

Distance, Virulent Burst, Stealth, Ambush and other skills’ poisons are outside this model. Avoid using direct stabs to predict a rotation that relies on those effects. Treat the forecasts as simulations until an independent recording matches the build, encounter and actions.

### Sigil of Power

Start from the unbuffed skill. The simulator reads the cast rate before PoB2 caps it at the cooldown and measures hit and lingering damage separately at every stage. It checks that the stage bonuses also work with the curse disabled. PoB2 supplies the leech rate for each stage with and without the curse. Stored uses start full and recharge in sequence. When the linked Second Wind support doubles the single native use, the simulator gives two casts. Extra life recovery from Second Wind III is left out. The simulation spends time and resources to cast the Sigil before the curse when an opening allows it. If the cast uses another weapon set, supply the combined round trip in `sigil_swap_seconds` or select `use_sigil: false`. The simulator uses the main set for defences and maximum mana and starts the circle after returning.

Compare `prediction` with `alternatives.without_sigil`. Check `sigil_casts`, `sigil_max_stage` and `sigil_uptime_seconds` alongside total damage. Each is a mean across trials. The default `sigil_position` of `return` assumes the player returns to the circle after every movement and counts the movement itself in uptime. With `leave`, a dodge or forced movement ends the benefit. Once the cooldown ends a fresh cast can replace the old circle, starting over at stage one. Phase breaks and new packs also clear the circle.

Hits use the stage when they land. Lingering damage retains the multiplier at application. Stage gains require mana spent inside and at least one second since the previous stage. The simulator assumes at most one gain per spending action and carries at most one stage of spare mana. These positioning and timing rules are modelling assumptions.

### Basic attacks between casts

PoB2 can also list Raise Shield and Parry as default attacks. The simulator requires one unambiguous attack. The explicit Bloodied Blade option below selects plain Sword Slash and leaves Parry unused.

Set `use_basic_attack: true` to let the character swing the weapon's own default attack while the main skill waits for mana or its cooldown. It is off by default. Off, the profile, the scenario echo and every result keep their earlier shape. The simulator reads the attack PoB2 grants for the weapons, such as Dagger Stab or Bow Shot, on the same disposable copy, enemy and weapon set as the main skill. The general rule requires one enabled Default Attack group on that weapon set with one stat set and no supports, cost, cooldown, reload, repeats, charges, Impale or damage over time. A default attack on another weapon set, or more than one candidate, is refused rather than guessed. The main skill must be a standalone direct hit. Curses, Sigil of Power, channels, poison, Viper's Bite, Falling Thunder combos and damage-over-time profiles are refused.

The basic attack is never used just because the main skill would not fit the window. Once started it finishes. It pays nothing, starts no cooldown and leeches at its own PoB2 rate. Compare `prediction.basic_attack` (mean uses, damage and `seconds` per trial) with `alternatives.without_basic_attack`, which repeats the same trials with the basic attack switched off.

PoB2 reports a cooldown-limited skill's time per use as its cooldown. Shroud, for example, shows 9.009 seconds. For a standalone direct hit the simulator uses one over PoB2's cast rate before that limit as the time each use takes. Shroud takes about 0.676 seconds. The cooldown runs separately from the start of each use. Damage, cost and leech per use stay as PoB2 gives them. This correction applies with or without `use_basic_attack`. Skills whose use rate also depends on repeats, reloads, stored uses, a chance to skip the cooldown or a linked debuff, curse or Sigil are refused instead. Check `measured.clock`.

### Pacing mana use

With `use_basic_attack: true`, add `pace_main_by_mana: true` to test a player who spaces out the main skill and uses free attacks between presses. A character spending 9 mana per press and recovering 1.9 mana per second waits at least 4.74 seconds between main starts. The first press has no added delay. Passive mana regeneration sets this interval. Flasks and leech can restore resources sooner, but the player still follows the chosen pace. The actual cooldown and the costs remain unchanged. This option requires positive mana cost and regeneration.

Check `prediction.main_spacing_seconds` for the minimum interval and `prediction.pace_wait_seconds` for mean idle time attributed to pacing. The example trial reports details under `mana_pacing`. For that trial add `pace_wait_seconds` to the usual time fields to reconcile elapsed time. The comparison `without_pacing` keeps the weapon fallback. The comparison `without_basic_attack` turns both options off. Neither comparison infers the rotation from a video.

### Sword Slash and Bloodied Blade

Sword Slash, the default attack PoB2 grants for swords, can be the main skill when its plain Strike is selected. The simulator checks that the group is PoB2's own weapon-granted Sword Slash with exactly its four known stat sets (Strike, Shockwave, Blood Wave and Sand Disk), no supports and no repeats, and that its damage per use is the mean of the hands' damage. Only the Strike is held to the usual main-skill guards. The stance variants are left out. A selected stance variant is refused. As a fallback, plain Sword Slash requires both `use_basic_attack: true` and an explicit `bloodied_blade_contacts` value for Bloodied Blade. Parry stays unused. Each Sword Slash deals its own measured damage once and takes its own attack time.

Bloodied Blade's gem describes two Strikes per use and an extra main hand hit when dual wielding. PoB2 reports one averaged hit per use. The simulator keeps that default and warns about a possible undercount. Set `bloodied_blade_contacts` to test one or two contacts with one sword, or up to three with two. Each contact uses the mean of the hands' damage with accuracy included. All contacts land at the end of one press. Each press still takes PoB2's measured time and pays its cost once.

This option assumes the uncharged Strikes stat set. It omits Parry, explosions, stances and Bleeding. PoB2 must report no applied supports, repeats, leech, gain on hit, relevant charges or damage over time. Both hands must have equal damage and speed when dual wielding. Curses, Sigil and Viper's Bite cannot be included. Check `measured.bloodied_blade` for the selected contact count and the hand readings. Actual contact counts and timings require gameplay evidence.

### Crossbow shots

A crossbow shot here is a skill PoB2's local data types as a crossbow skill that is neither a grenade nor a Load (Ammunition) skill, the weapon's own Crossbow Shot included. PoB2 adds the shot's share of the reload to its speed, and the simulator and `estimate_rotation_cost` both use that speed. The rotation tool reports the reload share as `reload_s_per_use`. PoB2's cast rate leaves the reload out, so five shots take longer than five divided by the cast rate. For a shot with a cooldown PoB2 caps the rate at the cooldown before adding the reload, and the rotation tool does not split the two: it leaves the reload out, marks the step's `seconds_basis` as `lower_bound` and says so in the step's `note`.

PoB2 copies a shot's cost from the Load skill of the same gem, and the Load skills in PoB2's data list no cost. For a shot whose own level data lists a Mana cost, PoB2's 0 per shot is therefore not a measurement. A shot whose own data lists no cost, such as Crossbow Shot, Requiem or Graven Stakes, is genuinely free and is not flagged. `rotation_cost.crossbow_mana_unknown(skill, mana_cost)` makes this check from PoB2's installed data for both tools.

A forecast whose main skill has an unmeasured cost still runs, with the shot's name in `costs_unverified`, a first warning and `mana_basis` on the prediction and on every alternative. The simulation spends no mana on the shot, so its mana waits and mana flask uses are lower bounds, its damage, DPS and main uses upper bounds, a kill time a lower bound, and `end_mana` is `null`. Do not use it to say a build is mana positive or sustains.

In the rotation tool the step carries `cost_unverified` and the round lists `costs_unverified`. `mana_per_round` and the mana regeneration limit are then lower bounds, listed in `lower_bounds`. `burst_from_full_mana.one_round_paid` is `null` with no lowest mana, `at_your_pace.mana_left_over` is `null` (a shortfall is given only as `mana_short_per_round_at_least`), and a run-out count is `full_rounds_before_empty_at_most`. When a limit is a lower bound or not verified, `limited_by` is `null` and `limits_s` gives each limit with its basis.

Plasma Blast is channelled to charge each shot before it is released, and how long a charge and release take is not verified. The rotation tool marks its step `release_time: "unknown"` and `seconds_basis: "unverified"`, so the round time is not a measured one. The simulator refuses it as a main skill for that reason and for its unmeasured cost.

### Energy Shield recharge

The simulator reads the recharge delay, recovery limit and effective points per second from PoB2. It starts with the recoverable pool. An unblocked damaging hit restarts the delay, even when the shield is empty. Dodges, blocks, life costs and the model's net life loss leave the timer alone. Recharge can continue during movement, travel and phase pauses. When enabled, `prediction.energy_shield_recharged` and `prediction.end_energy_shield` give trial means. The example trace records shield values and the number of delay resets appears in `example.es_recharge`.

Recharge assumes the measured rate and delay remain constant. Separate Energy Shield regeneration, leech, recharge redirected to life, conditional starts after a stun and skills that force recharge can change actual recovery. The simulator does not infer those events from damage. Incoming hit estimates also omit changes in armour effectiveness with hit size and separate Guard or Aegis pools.

### Flasks, skills and comparisons

Inspect `profile` before using a result. Where readings are unavailable, supply the label and starting charges in `flask_overrides`. For example, an unmodified Grand Mana Flask with a full start and no credited charge gain can be represented by the following input.

```json
{"mana_flask":{"charges":75,"capacity":75,"cost":10,"recovery":110,"seconds":2.5,"per_kill":0,"per_second":0}}
```

Set `per_kill` and `per_second` only with evidence for the encounter. A missing flask gives no recovery. A partly filled flask needs explicit starting charges. Use `life_flask` in the same way. Set `mana_threshold` or `life_threshold` in the scenario as a fraction between zero and one. Use `use_curse` and `use_flasks` to turn a behavior off.

`prediction` gives the most frequent outcome and median elapsed time among trials with that outcome. Ties favor death then timeout. Other quantities are averages across all trials. `alternatives` compares removing flasks, the curse or the Sigil with everything else fixed. The optional trace shows one example trial. A trial count of 100 reduces sampling noise. It says nothing about how closely the model matches the game.

For Essence Drain, look for both hit and debuff readings and the curse delay. Resonating Shield uses complete pulses with life and mana paid at the start of each pulse. The raised shield and changing enemy armour are approximations. A Falling Thunder `combo` is an explicit hypothesis with `shock_chance` per attack, `shock_seconds`, `builder_seconds`, `builder_hit`, `builder_mana_cost`, `builder_life_cost` and `extra_hit` for the charged attack. Confirm a legal zero-charge Shock source and Siphoning Strike with `review_build` first. Never assume every projectile hits the boss. Use `simulate_combat_loop` separately for trigger energy and cooldown studies. Never add its DPS to this forecast.

## Measure gameplay accuracy locally

Keep benchmark files under an ignored directory such as `_scratch/playtest/run01`. This workflow uses a local PoB2 export, a video player for manual annotation and `ffprobe` on PATH. It does not drive the game or upload recordings. Use ordinary gameplay captured with your own recorder. Keep clips, character exports and predictions private.

1. Save each matching PoB2 XML or plain export code in the run directory. Check that gear, gem variants, points, enemy setting, area level and game patch correspond to the player you will record. Use the same starting resources and flask charges. Include map modifiers and difficulty in the target description.
2. Create `plan.json` there. Give each attempt its own ID even when repeating a setup. Use a stable session ID for all footage from a sitting, including trims and re-encodes. Start with calibration runs. Tune any movement and flask assumptions on **calibration only**. Then prepare a new set of held-out fights with fixed inputs before playing them. Keep whole recordings and play sessions on one side of the split. Save the JSON score output from each run. When scoring the next run, include each earlier report with `--prior path/to/report.json` to flag reused session IDs and clip bytes. Re-encodes with a false new session ID cannot be detected. Include poor attempts.
3. Run the prepare command below. It saves `predictions.json` and an empty `observations.json` without overwriting existing files. Save the prediction checksum independently before recording. A checksum catches accidental changes. It cannot authenticate the player, gameplay, prediction date or declared patch.
4. Record continuous footage with visible mana, life, flasks and enemy death. Put local MP4, MKV or WebM files in the same folder. Fill the observation template from the footage. Keep identity fields intact. Use seconds from the start of the clip. Mark the first controllable combat frame and the first kill or death frame, or stop at the preset horizon for a timeout. Count actual flask activations. Mark `mana_wait` only if insufficient mana delayed an intended use. Review the annotation against the clip before setting `confirmed_in_game` to true. If the attempt differs from the planned setup, record the mismatch and repeat the entire evaluation with a corrected plan.
5. Run the score command. It checks video presence, duration, content duplicates, overlapping intervals, split reuse, exact roster and build identifiers. It relies on human judgement for what happened on screen. Do not use synthetic clips, PoB2 screenshots, tooltips or simulations as evidence of play.

Example **calibration** plan with illustrative numbers, to replace before collecting data.

```json
{
  "patch": "1.0.0",
  "fights": [
    {
      "id": "bow01", "session": "session01", "split": "calibration", "build": "bow.xml",
      "target": "Replace with boss, area level and modifiers",
      "scenario": {"kind":"boss","target_life":50000,"seconds":45,"active_seconds":3,"period_seconds":4}
    }
  ]
}
```

```powershell
.venv/Scripts/python.exe -m poe2_mcp.gameplay prepare _scratch/playtest/run01
.venv/Scripts/python.exe -m poe2_mcp.gameplay score _scratch/playtest/run01
```

### Using Twitch, YouTube and other public gameplay

Start by checking whether the creator shared the **actual loadout in the fight**. A guide can contain several skill sets, item sets and passive trees. A present-day ladder character can differ from the recorded character. Keep alternate setups, later updates and anonymized copies used to turn off buffs in development.

Stage a development candidate with a public build link and a source. The parent directory must exist and the destination must be new.

```powershell
.venv/Scripts/python.exe -m poe2_mcp.gameplay_sources _scratch/guide-candidate https://pob.codes/b/WnPuy9SivZ4 --source 'https://www.youtube.com/watch?v=GM6iCYxc9B8'
```

This downloads the PoB code only. It also accepts `https://pobb.in/<id>`. The command saves cleaned `build.xml` and `candidate.json` with the source, digest, active selections and other loadouts. The XML main skill is a hint. Verify the actual active effect in PoB2 because a gem can grant more than one effect. The intake command never scores the video. Check the file for remaining personal details before sharing. Only use footage you have permission to process. A title, chapter length, sparse preview or creator's reported time is insufficient to annotate a fight. Measure the first controllable frame, outcome, resources and flask uses from continuous footage.

- Use `calibration` for tuning and for any footage used to choose settings.
- Use `retrospective` for previously viewed public recordings with scoreable fights. Do not measure time across a cut. Keep an incomplete or unmatched candidate in the screening log.
- For `holdout`, select whole unseen recordings before seeing outcomes. Have a curator verify the game patch, encounter, build and initial resources without revealing titles, comments, timers or outcomes to the predictor. Fix the roster and forecast first. Have a separate annotator mark fights without access to predictions. Record all attempts in the selected interval, including deaths. Keep a log of exclusions. Never infer target health, attack windows or player skill from the test outcome.

Add a `source` object to each public entry in `fights`. This illustrative example is for a previously viewed clip. Replace every identity and evidence field with the actual details. Use a stable public creator ID rather than a display name. Reuse the same session ID for all cuts from one sitting.

```json
{
  "video_id": "youtube:example1234", "creator": "example_channel",
  "upload_date": "2026-12-15", "target_life_basis": "datamined_table",
  "target_life_reference": "Table and row for this area, difficulty and modifier set",
  "patch_evidence": "Recording shows the patch in the login screen",
  "build_evidence": "creator_pob_link", "build_matched": true,
  "unedited_vod": false, "has_cuts": true, "exposure": "highlight_or_clip",
  "outcome_blind": false, "preselected": false
}
```

For retrospective footage only, use an explicit JSON `null` for any `mana_wait`, `mana_flask_uses` or `life_flask_uses` you cannot verify. Keep all three keys. The corresponding metric uses only known values and reports its own count in `mana_wait_n`, `mana_flask_n` or `life_flask_n`. A zero count gives a null metric. Calibration and holdout still require every observation. The outcome and timing rules are unchanged. Older prediction files retain their original scoring fingerprint and cannot support a reliability claim against changed scoring code.

For Twitch use `twitch:<VOD number>`. A public holdout requires `unedited_vod`, `build_matched`, `outcome_blind` and `preselected` to be true, `has_cuts` false, `exposure` set to `unseen` and a matching source of build evidence. These declarations depend on human verification. For a new evaluation list one preselected fight ID per public creator or private session in the plan's top-level `independent_units` array. This prevents one long VOD dominating the confidence check.

Keep a text file of previously screened platform IDs, one per line, and include it along with all earlier score reports. Neither file is discovered automatically.

```powershell
.venv/Scripts/python.exe -m poe2_mcp.gameplay score _scratch/playtest/run02 --prior _scratch/playtest/run01/report.json --exclude-sources _scratch/playtest/seen.txt
```

The reported `reliability_90_supported` applies only to the declared benchmark. It requires the sample and session checks below, the same scoring rules, and a 95% Wilson lower bound of at least 90% on the preselected independent fights. Even a perfect record needs at least 35 independent units. A checksum cannot establish independence, prove the date of a prediction or verify that the annotator supplied all prior reports. Older predictions without the new roster and scoring version remain diagnostic. Keep footage, personal data and exported characters out of git.

### Reading the result

The primary measure is the fraction of all held-out attempts that predict both the right outcome and the time to kill or death within 10% of the observed duration. A wrong outcome or a timeout scores a miss. A correct timeout still counts for outcome accuracy. The benchmark also reports per-encounter results, absolute flask-count error and Brier scores for death and mana waits. A Brier score of zero means perfect probability predictions. Lower is better.

`sample_target_met` needs at least 90% success, 30 held-out fights, three distinct measured main skills and three held-out recordings, with at least five fights of each kind. These are project thresholds. A sample of 27 successes in 30 attempts meets the point estimate, but the uncertainty is large. The fight-level interval, `unadjusted_fight_wilson_95`, assumes independent fights and can be too narrow when attempts share a session. Inspect the independent session count and failures by build. The stricter `session_lower_bound_met` also requires the 95% Wilson lower bound on the proportion of entirely correct sessions to reach 90%. Even 30 perfect attempts in a single sitting count as just one successful session. Repeated fights from one session may be correlated. Do not generalize to other builds, patches or players. An independent reviewer should inspect the footage and check for selection bias. If you change the model after seeing a failure, those runs become development data. Freeze new predictions and reserve fresh footage for the next evaluation.
