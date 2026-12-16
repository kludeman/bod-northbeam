# Senior AI Take-Home: Orchestrated Agentic Build

Blue Orange Digital · Candidate assignment

## Why we're asking

Blue Orange helps private equity firms and their portfolio companies build on modern data foundations like Databricks, and increasingly put agentic AI on top of them. For senior roles, we want to see what you build and hear how you think about it. This is a small, well-defined build. We care more about your decisions and how you explain them than about polish.

## The scenario

A private equity (PE) firm just closed on Northbeam Services, a fictional 200-person business-to-business (B2B) services company. The operating partner wants a key performance indicator (KPI) baseline she can trust within 30 days. The company's data lives in three systems that don't agree: an accounting system, a billing system and a customer relationship management (CRM) system. Today analysts spend weeks cleaning, mapping and reconciling before anyone trusts a number.

Build the agentic system that takes a new portfolio company from raw exports to a reconciled, human-approved KPI baseline, and shows exactly where it needed human judgment.

## What to build

An **orchestrated agentic solution**: several agents with distinct responsibilities, coordinated by an orchestration layer you design (a supervisor or planner, a graph, a workflow, handoffs, whatever you think fits).

Minimum requirements:

- At least **three agents with distinct roles** (for example a profiler, schema mapper, reconciler, verifier or report writer; the design is yours).
- An **explicit orchestration layer**: how work is routed, how state and context pass between agents, and what happens when an agent fails or returns something wrong.
- **Every number in the output traceable** to source rows.
- At least **one guardrail or check** against wrong or invented numbers.
- A **human-in-the-loop checkpoint**: the system pauses for a person to approve or edit its mapping before it calculates anything.

**Tools are your choice.** Claude (Agent SDK, managed agents, skills), OpenAI Agents SDK, LangGraph, CrewAI, AutoGen, open-source models, Databricks Free Edition or its agent tooling, or anything else. No paid enterprise license is needed. Your tool choice is part of what we look at, so tell us why you picked it.

**Use AI to build it.** We expect you to use coding assistants and AI tools. Tell us what you used and where. Save your prompts and session history as you go, because we ask for them.

## The data

The `data/` folder holds synthetic data (no real company data). It's messy on purpose.

- `gl_export.csv`: 12 months of general ledger lines (entry_id, date, account, description, debit, credit)
- `billing_invoices.csv`: invoice_id, customer, invoice_date, amount, status, paid_date
- `crm_opportunities.csv`: opp_id, account, stage, amount, close_date, owner, notes
- `target_kpis.md`: the KPIs to map to and how each one is defined: monthly revenue, gross margin %, EBITDA (earnings before interest, taxes, depreciation and amortization), days sales outstanding (DSO), top-10 customer concentration and pipeline coverage

We planted several problems in the data and kept an answer key. We'll compare it with what your system finds.

## What your system must produce

1. **A data-quality report**: every issue found, its severity, what was fixed automatically and what needs a human decision.
2. **A proposed mapping** from source fields and accounts to the target KPIs, paused for approval before anything is calculated. A simple approve-or-edit step is fine (command line, a file or a small UI).
3. **The approved KPI baseline**, at the frequency `target_kpis.md` gives for each KPI, with every number traced to source rows and general ledger revenue reconciled to billing.

*Bonus:* what your system would do differently on the second acquisition, meaning what it would reuse or learn.

*Bonus:* a loop, where a later agent sends work back to an earlier one (for example a verifier rejecting a mapping that doesn't reconcile).

## What to send us

1. **Code** (a repo link or zip) with a README that lets us run it, plus your system's output for the three items above.
2. **Your prompts and AI session history.** Export the chats or coding-agent sessions you used to build it, or put your key prompts in a `prompts/` folder in the repo. Include the prompts your agents run on.
3. **A short doc or deck (about 5 to 7 slides)** that we'll use to run the walkthrough. Cover:
   - an architecture diagram and each agent's job
   - how orchestration and state work
   - why you chose your tools, and what you'd use at enterprise scale
   - how you got from your first prompt to the result, including one prompt that didn't work and what you changed
   - which AI tools you used to build it, where they helped and where you had to step in
   - what broke, and how you'd know the output is right
   - what you'd do with another week
   - a plain-language note to the operating partner on what it would take to run this for every new acquisition (platform, cost drivers, risks, rough timeline)
   - one opinion about agent tooling that most people would disagree with

Optional: a screen recording of up to 10 minutes.

## Time and scope

Plan on about **2 to 3 hours**. Keep it narrow. A small system that works and that you can explain beats a sprawling one. You can spend more time if you want; tell us how long you spent. A rough doc in bullet points is fine. Please send it back within **5 business days**. If the timing doesn't work, tell us.

## What happens next

A 60-minute walkthrough with our team: about 15 minutes for you to demo the system and present your doc or deck, then 45 minutes of questions. We'll change one requirement on the spot (for example a new data source or a new metric) and talk through how you'd handle it. Expect detailed questions on orchestration, failure modes, your prompts and how you'd test it.

Questions at any point: reply to your recruiting contact.
