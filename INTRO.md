# Lateralis: 3-minute intro script

About 420 spoken words, which takes about 3 minutes at a calm pace. Open the web app on the **Overview** page
before you start (http://127.0.0.1:8000). Stage cues are in *italics*. Read the quoted lines aloud.

---

## 0:00–0:30 · The hook

*Overview page, top of the page.*

> "Attackers almost never go straight to the database. They break into one ordinary PC, steal a
> password, and hop from machine to machine until they reach something valuable. This is called
> lateral movement. In India, a breach takes about 263 days to find on average.
>
> Most security tools judge each login on its own. But an attacker using a stolen password looks
> like a normal user. One login at a time, nothing looks wrong."

## 0:30–1:15 · The idea

> "My project is called **Lateralis**, from *lateral movement*. Instead of asking 'is this login
> suspicious?', it asks: **where will the attacker go next, and how do we stop them before they get there?**
>
> I treat the company network as a graph that changes every hour. Users and machines are the nodes.
> Logins and connections are the edges. A temporal graph neural network learns from the history of
> that graph and predicts the attacker's next hop."

*Scroll to "Observe. Forecast. Defend." and the pipeline.*

> "The pipeline has eight stages. Raw logs become hourly graph snapshots. The model combines graph
> attention, which looks at each machine's neighbours, with a GRU, which remembers earlier hours.
> Its probabilities are calibrated, so 70% really means about 70%. From those, it ranks the most likely
> full paths to critical assets like the domain controller. Then a defense simulator picks the action
> that cuts the most risk while blocking the least normal traffic."

## 1:15–2:15 · Does it work?

*Results page.*

> "I tested on 45 networks the model had never seen, with 196 next-hop predictions.
>
> The true next hop is in the model's top 5 guesses **70%** of the time. Random guessing gets 9%, and
> a rule-based baseline gets 66%. The model's probabilities are also about twice as reliable as the
> baseline's: calibration error is 0.095 against 0.198.
>
> Most importantly, the attack is caught before it reaches its target in **73%** of cases, against 56% for
> the rule-based baseline.
>
> On defense, the recommended next cut blocks only **0.3%** of normal traffic. Combined with standard
> containment, isolating the infected machine, you get both a fast response and protection if the
> attacker already holds other stolen passwords."

## 2:15–2:45 · Where it falls short

> "Predicting the exact full path is harder. It needs three to six correct guesses in a row, so the
> exact path is in the top 5 only 17% of the time. My target was 70%. The fix is to rescore paths at
> every step rather than reusing one snapshot."

## 2:45–3:00 · Hand-off to the demo

*Click **Live console**.*

> "Everything runs end to end today on synthetic networks with labeled attack paths. Next, I'll use
> real data: the LANL authentication logs, then CICIDS2017 and UNSW-NB15.
>
> Now let me show you a live forecast on a network the model has never seen."

---

## If you're running long

Cut the defense paragraph in "Does it work?" (saves about 20 s). The demo covers it anyway.

## Numbers to remember

| Metric | Lateralis | Rule-based | Random |
|---|---|---|---|
| Next hop in top 5 | **70%** | 66% | 9% |
| Calibration error (lower is better) | **0.095** | 0.198 | n/a |
| Caught before target | **73%** | 56% | n/a |
| Exact full path in top 5 | 17% | 14% | 0% |
| Normal traffic blocked by next cut | 0.3% | | |
