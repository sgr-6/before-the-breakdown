# Team brief: Fore-Sense in simple words

Read this first. It takes about 10 minutes. (For every technical detail, see `CONTEXT.md`.)

---

## New in version 2 (read this if you saw version 1)

Our product now has a name: **Fore-Sense** ("see failures before they happen").

- **More eyes on every machine.** Each tool now has 15 sensors instead of 6. The new ones include
  pump temperature, foreline pressure, coolant flow and temperature, and RF reflected power.
  Each one is tied to the part it watches. With more sensors the AI predicts better
  (score 0.69 → 0.75), names the right broken part more often (89 % → 93 %) and guesses the
  time left more accurately.
- **Two kinds of users.**
  - Technicians open the dashboard with no password and see only what they need to repair.
  - Managers sign in by choosing their position (Plant Manager, ...). A 6-digit code is emailed
    to them. Only managers see money, the planner, the model scores and the audit log.
- **It calls the technician by itself.** When a machine starts wearing out, Fore-Sense creates a
  job and picks the best technician: right skill, on shift, free, nearest. You can watch them go
  from assigned to on the way to working to done.
- **Self-healing mode (Auto-Protection).** If a machine is about to break, or gets dangerously hot
  or shaky, the software:
  - finishes the current wafer and stops new ones;
  - slows the motors and lowers the power;
  - runs the chiller at full and closes the gas valves;
  - saves the data for engineers.

  The machine then wears more slowly, so the countdown grows (for example "61 h → 106 h"), and a
  technician is called. Every step appears in a timestamped log.
- **Preventive measures.** For each warning stage the screen says what to do *before* it breaks
  (change pump oil, clean the heat exchanger, retune the RF match...), how long it takes and what
  it costs. One click books it.
- **Alarms you can hear.** Critical sounds like a siren and repeats until someone acknowledges it.
  Warnings give two beeps and info gives a soft chime. Critical alerts can also be emailed to managers.
- **A smarter assistant.** It runs on OpenRouter AI with 5 keys that take turns. You can ask
  anything, for example "vibration of ETCH-04 five hours ago", "what does fixing it cost" or
  "book a repair". It looks up the live data itself, and still works offline for common questions.
- **Tested on real factory data.** On a real Lam 9600 etch machine our method caught 20 of 21 real
  faults with only 5 % false alarms. On the hard PHM 2018 data (machines the model never saw, a
  day ahead) it is only a little better than guessing, and we say so honestly.
- **Online hosting.** The app is ready for Render: every push to GitHub updates the website
  automatically.

---

## The problem in one line

Machines in a chip factory break down suddenly, and every surprise breakdown costs a lot of money.
**Our software warns you before a machine breaks, tells you why, and tells you when to fix it.**

---

## The story (use this when explaining to anyone)

A chip factory ("fab") has machines called **etch tools**. Each one has three parts that wear out:

| Part | What it does | Everyday comparison |
|---|---|---|
| **Vacuum pump** | Keeps the chamber at low pressure | Like a car's engine |
| **RF generator** | Powers the plasma that etches the chip | Like a car's battery/alternator |
| **Chiller** | Keeps the chamber cool | Like a car's radiator |

Before a part breaks, it gives small warning signs, just like a car makes strange noises before
it breaks down:

- A worn **pump** → pressure goes up, the machine vibrates more, it draws more current.
- A worn **RF generator** → power drops, current goes up, it gets a bit hotter.
- A worn **chiller** → temperature goes up, gas flow drops.

Humans can't watch thousands of sensor readings all day. **Our system does it for them.**

If a machine breaks **by surprise**, it costs about **$295,000** (half a day of lost production,
ruined wafers, the spare part). If we fix it **on purpose** before it breaks, it costs about
**$95,000**. If we wait for the next **planned shutdown**, it costs only the part, about **$15,000**.
So knowing *when* to fix matters a lot.

---

## What our system does (the 5 answers it gives)

For every machine, every hour, it answers:

1. **"Is something weird?"** → an *anomaly score* (how unusual it looks compared with a healthy machine)
2. **"Will it break soon?"** → *chance of failure in the next 24 hours* (e.g. 79%)
3. **"How long does it have?"** → *remaining life* (e.g. "18 hours, probably between 0 and 44 h")
4. **"Which part?"** → pump, RF generator or chiller
5. **"Why do you think so?"** → plain-English reasons, e.g. *"chamber temperature rising over last 24 h"*

And for the whole factory:

6. **"What should we fix, and when?"** → a repair plan: *fix now / fix in 6 hours / wait for the shutdown*,
   taking into account that we only have a limited number of technicians, plus **how much money that saves**.
7. **"Ask the AI"** → a chat assistant (a local AI running on a laptop) that answers questions and writes
   repair work orders using our live data. *(Built, but not yet connected to the real AI laptop.)*

---

## How it works (no maths)

Think of it as 4 steps:

**Step 1: a pretend factory (the simulator).**
We don't have a real fab, so we built a realistic fake one in code: 8 machines, 6 sensors each
(temperature, pressure, vibration, RF power, gas flow, current), parts that slowly wear out and break,
plus normal "noise" like day/night temperature changes and recipe changes, so it isn't too easy.
It runs hour by hour, like a clock (1 simulated hour = 1 real second by default).

**Step 2: looking at trends, not single numbers.**
One reading can be noisy. So for each sensor we look at the **average**, how **jumpy** it is, and whether
it is **trending up or down** over the last 6 and 24 hours. Like a doctor checking your temperature over
a few days, not just once.

**Step 3: the "brains" (machine-learning models).**
We trained models on 40 pretend machines × 3,000 hours of history where we *know* what broke and when.
They learned the warning patterns. Main tool: **LightGBM** (a fast, popular model for table data).
- One model gives the **chance of failure**.
- One model guesses **which part**.
- Three models give the **remaining life with a range**, and we **calibrate** the range so that
  "80% range" really means right about 80% of the time.
- One model (**Isolation Forest**) just says "this looks unusual", without needing failure examples.
- The **reasons** come from a standard explanation method (**SHAP**) that shows which signals pushed the risk up.

**Step 4: the dashboard and the planner.**
A web page shows everything live. The planner compares costs (fix now vs wait) and uses Google's
**OR-Tools** to schedule repairs when there aren't enough technicians to fix everything at once.

---

## Is it actually good? (be honest with judges)

**On our pretend factory:**
- It catches about **79% of failures** a day in advance.
- It beats a simple "alarm if a sensor is too high" rule.
- It names the right part **90%** of the time.
- The remaining-life guess is off by about **21 hours** when a failure is near.

⚠️ These numbers are **too good to be fully trusted**, because we built the pretend factory ourselves.

**On real public data (the honest numbers):**
- **AI4I 2020** (a well-known machine-failure dataset): very strong. Score **0.88** (out of 1; random guessing
  ≈ 0.03), and it identifies the type of failure **98%** correctly. *But this dataset is known to be easy.*
- **SECOM** (real data from a real chip production line): **hard**. When we train on the past and test on the
  future, we are **about 2× better than random guessing**. That's the realistic level for messy real factory data.

**Our line for judges:** *"We show the hard, honest number, not the flattering one."*
Judges respect this much more than a suspicious 99%.

---

## What makes us different from other teams

1. **Real semiconductor data** (SECOM), not just a toy dataset.
2. **Explains itself** in plain English.
3. **Says when to fix and how much money it saves**, not just "alarm!".
4. **Honest, calibrated** numbers, and we tell you where it's weak.
5. **Works completely offline**, so the venue wifi can't break our demo.
6. **Local AI assistant** (no cloud, data stays in the factory).

---

## How to run it (on the main laptop)

Open a terminal in the project folder, then:

```bash
.venv/bin/uvicorn pdm.api.app:app --app-dir src --port 8000
```

Open **http://localhost:8000** in a browser. That's it.

Other useful commands:

```bash
.venv/bin/python scripts/train.py
```
(re-trains the models in ~10 seconds and prints the scores)

```bash
.venv/bin/python scripts/validate_real.py
```
(prints the real-data scores)

```bash
.venv/bin/python -m pytest -q
```
(runs our 8 automatic checks; all should pass)

---

## The dashboard: what's on the screen

- **Top bar:** simulated hour, speed buttons (0.5× / 1× / 4× / 10×), **Pause**, **Step +1 h** (move forward one hour at a time).
- **Left:** the 8 machines as cards. **Green** = fine, **yellow** = watch it, **red** = likely to fail soon,
  **grey** = being repaired. Below: the **events log** (what happened and when).
- **Middle:** the selected machine: failure chance, remaining life, likely part, "why" reasons, and live
  charts of every sensor (the suspicious ones glow yellow). Buttons: **Break pump / Break RF generator /
  Break chiller** (to create a fault for the demo) and **Repair now**.
- **Right:** **Maintenance plan** (press *Plan*), **AI assistant**, **Data drift** (is live data different from
  what we trained on?), and **Model quality** (our scores).

---

## The live demo (about 3 minutes)

1. **Open:** "A surprise breakdown of one of these machines costs about $295,000. We see it coming."
2. **Show the fleet:** all green, charts updating hour by hour.
3. **Click a machine → "Break chiller".** Tip: press **Pause** and use **Step +1 h** to walk through it slowly
   while you talk, or use 1×/4× speed.
4. **Watch:** within about 10–20 simulated hours the card turns **yellow then red**, it says **"chiller"**,
   and the reasons say **"chamber temperature…"**. The temperature chart glows. The events log records the alert.
5. **Press "Plan":** shows which machines to fix now vs later, and **the money saved** (e.g. "$1.1 million").
6. **Press "Repair now"** (or let it break: the log then says *"It had been flagged before failing"*).
7. **Finish with honesty:** show the Model quality panel and explain the real-data numbers.

⚠️ Don't use 10× speed during the demo. The machine may break before you finish talking.

---

## Questions judges might ask, with answers

**"Is this real data?"**
The live demo uses a realistic simulator (no fab would give us live access). We **validated the same approach on
real data**: SECOM, from a real semiconductor line, and AI4I 2020. Those numbers are in the Model quality panel.

**"Why is the real SECOM score so low?"**
SECOM is famously hard: 590 noisy sensors, lots of missing values, only 104 failures. We tested it the honest way
(train on the past, predict the future). About 2× better than guessing is realistic. Many projects report higher
numbers by shuffling the data, which isn't how a real factory works.

**"How do you know the remaining-life range is trustworthy?"**
We calibrate it on separate data (a method called *conformal prediction*), so the "80% range" contains the true
answer about 77–81% of the time. Before calibration it was only 64%.

**"How do you explain predictions?"**
We use SHAP, a standard method that shows how much each signal pushed the risk up, and we turn it into
plain sentences.

**"Where do the dollar figures come from?"**
They are reasonable estimates for one etch tool (about $20k per hour of downtime). They can be changed easily.
The *method* (comparing expected costs) is the point.

**"Does it need the internet or cloud?"**
No. Everything runs on one laptop, including the AI assistant (via Ollama).

**"Why not deep learning?"**
For this kind of table data, LightGBM is faster, more accurate and easier to explain. It trains in 10 seconds on a laptop.

---

## What is NOT done yet

- The **AI assistant** isn't connected to the real AI laptop yet. Right now it shows "AI assistant offline".
  To connect: run Ollama on the teammate's laptop and start our server with
  `OLLAMA_URL=http://<their-ip>:11434`.
- An optional extra AI anomaly model (LSTM) was **not built**.
- The **data drift** panel can show warnings in the first few hours of a run. It's fine to skip it in the demo.
- The code is in the project folder, but **most of it is not on GitHub yet** (we paused git on purpose).

---

## Who to ask / where to look

- Simple overview → this file (`TEAM_BRIEF.md`)
- Full technical details, every setting and number → `CONTEXT.md`
- How to run + results table → `README.md`
- Code: simulator `src/pdm/data/`, models `src/pdm/models/`, server `src/pdm/api/`, web page `dashboard/`
