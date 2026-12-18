# Cosimo publishing hub

Selected 18 November 2026: **BrightBean Studio**. This folder contains the small
deployment and content-handoff additions; BrightBean supplies the composer,
calendar, media library, scheduler, provider adapters, analytics and inbox.

Fork: https://github.com/Cosimo-Medici/brightbean-studio

Upstream revision: `14b92fc18549de47d42e62054215b38b4d994449`.
Postiz comparison revision: `2f24e10f2204295f66a1999679e9896db3cb2094`.

## Decision

| Requirement | BrightBean | Postiz |
|---|---|---|
| Fork, self-host, modify | AGPL-3.0 | AGPL-3.0 |
| Written posts and PNG cartoons | LinkedIn personal and company adapters | LinkedIn personal and company adapters |
| Personal LinkedIn starting access | Separate OIDC + Share path | Current adapter requires organization/Advertising scopes too |
| Native calendar and scheduling | Yes | Yes |
| Incoming social comments | Inbox, threads, assignments and reply API; permission-dependent | No comparable incoming inbox verified in inspected code |
| Personal LinkedIn analytics | Not implemented | Not implemented |
| Company LinkedIn analytics | Implemented; platform approval required | Implemented; platform approval required |
| Integration retries | Explicit request-key replay; Cosimo adds atomic creation/finalization | Durable Temporal publishing; no comparable creation request-key contract found |
| Local infrastructure | Web, worker, PostgreSQL | App, PostgreSQL, Redis and Temporal stack |
| X / LinkedIn PDF documents | Gaps in inspected providers | Broader coverage, including X and PDF |

BrightBean removes more of the initial LinkedIn content/inbox integration work
and has the simpler deployment. Postiz remains a good alternative if X or PDF
publishing becomes an immediate requirement. This was a source comparison and
a live BrightBean local evaluation, **not** a live platform benchmark of both.
Neither product makes platform approvals disappear.

### Evidence

- [BrightBean personal provider](https://github.com/brightbeanxyz/brightbean-studio/blob/14b92fc18549de47d42e62054215b38b4d994449/providers/linkedin_personal.py)
- [BrightBean inbox API](https://github.com/brightbeanxyz/brightbean-studio/blob/14b92fc18549de47d42e62054215b38b4d994449/apps/api/routers/inbox.py)
- [BrightBean post API](https://github.com/brightbeanxyz/brightbean-studio/blob/14b92fc18549de47d42e62054215b38b4d994449/apps/api/routers/posts.py)
- [Postiz personal provider](https://github.com/gitroomhq/postiz-app/blob/2f24e10f2204295f66a1999679e9896db3cb2094/libraries/nestjs-libraries/src/integrations/social/linkedin.provider.ts)
- [Postiz OAuth setup](https://docs.postiz.com/self-host/providers/linkedin)
- [LinkedIn Share permissions](https://learn.microsoft.com/en-us/linkedin/consumer/integrations/self-serve/share-on-linkedin)
- [LinkedIn approved API access](https://learn.microsoft.com/en-us/linkedin/marketing/increasing-access?view=li-lms-2026-03)

The BrightBean personal-provider error text says personal analytics do not
exist. Treat that explanation as outdated: LinkedIn documents approved member
analytics permissions. The implementation gap in this provider remains real.

## Current operating checkpoint — 20 November 2026

**Later Phase 1 reconciliation:** authenticated LinkedIn history shows Monday's
Anthropic piece (`urn:li:activity:7528153226517475329`) and Wednesday's Sequoia
piece (`urn:li:activity:7528864795358429184`) already live outside this hub.
Their existing native records are now published history, preserving source IDs,
captions and assets; zero drafts/queued posts remain. No provider call or synthetic
PublishLog was made. Exact external publication timestamps remain null, and saved
internal notes explicitly distinguish imported source copy from published copy.
Native UI readback shows **Sent 3** and **No queued posts**. This supersedes the
one-published/two-draft inventory recorded below.

Three historical unknown references now have observed published versions
(reporting efficiency, Power by the Hour and Sequoia); seven remain unresolved.
Exact historical copy/media equality and full account-export coverage are not
claimed. Receipts: `cosimo/private/history-2026-11-20/`. Existing pre-repair backup:
`cosimo/private/backups/20261120T185509Z`.

The publisher now runs in its own [Cosimo Publishing Railway project](https://railway.com/project/7c928eae-6186-412e-b796-902471261595), separate from the product. [Open the hosted hub](https://publisher-web-production-e78fb5fd.up.railway.app). Web, one worker, dedicated PostgreSQL and private media storage are deployed; state/media/key and real LinkedIn identity checks passed. The local worker is stopped and requires an explicit compose profile to restart. The hosted OAuth callback is registered and the journal destination is migrated. Daily remote backup and an isolated restore from the actual private backup bucket also passed: 95 tables, eight media objects and three encrypted values recovered. The old local backup LaunchAgent is disabled. See [hosted operation and recovery](railway-cutover.md) for exact resources and receipts.

Google sign-in is verified on the hosted hub: use **Log in with Google** as `ecp@medici.ai`. The dedicated internal Google Cloud project is `cosimo-publishing`; actual OAuth returned to the original account/calendar without creating another workspace. Public signup remains closed, the original password fallback is preserved, and Google credentials are included in hosted recovery configuration. Details and private verification receipt are in [hosted operation and recovery](railway-cutover.md).

Friday revision 4 was published once through the native worker at 11:58 a.m.
Eastern, before the subsequent lunchtime scheduling instruction:
https://www.linkedin.com/feed/update/urn:li:share:7529588949397422080/.
The earlier inventory at publication was one published post and two unscheduled
drafts; the later reconciliation above supersedes it. All three source IDs match their existing journal records; none was
recreated. Historical permalink records and ten unresolved historical publication
states remain reference evidence, never input to draft creation.

The web and worker now run the same rebuilt image. Deployed source hashes were
read back from both services. The LinkedIn image adapter now forwards the saved
post/media description as `content.media.altText`, per the [LinkedIn schema](https://learn.microsoft.com/en-us/linkedin/marketing/community-management/shares/post-api-schema).
Request construction was checked against the actual saved Friday image description;
provider acceptance awaits a subsequent approved post. Friday was not edited or
republished. The native recurring publishing task is running without recorded
failure in the observed cycles.

Real HTTP/PostgreSQL checks in `verify-publishing-operations.py` passed for native
planned-day batch scheduling, isolated rescheduling, withdrawal, new-account
12:15 defaults and winter/summer timezone calculation. Disposable records were
removed; no provider calls or new publication occurred. Current posts, slots,
media hashes and publish logs matched before and after. Private receipts live in
`cosimo/private/operations-2026-11-20/verification.json`.

A fresh snapshot including the published post, both drafts, five lunchtime slots
and eight media files restored successfully across 95 tables, with saved-key
decryption and unchanged live state. See `restore-rehearsal.md`. Local source
changes remain uncommitted. Always-on hosting is now deployed. Off-machine recovery
is verified for the 20 November hosted snapshot. Company/inbox access and actual timed platform publication remain outstanding. The older dated
sections below are historical setup evidence, superseded by this checkpoint.

## Local operation (retained recovery environment)

### Standing publishing time

Eliot's clarification of 20 November 2026: approve the whole week's batch in
one go on Monday, then schedule each approved post for its own planned day.
No repeat approval is needed on publication day. Slots must be after noon for
the lunch crowd: configured at **12:15 p.m. America/New_York**. Approval time
does not determine publication time; preserve the planned cadence rather than
moving the batch into the next available slot. The connected account has
Monday–Friday lunchtime slots; availability does not require daily posting.
Keep this workspace in America/New_York for DST handling. New-channel source
defaults in `apps/calendar/services.py` also use weekday 12:15 p.m.
Existing published posts are unchanged.

Run from the repository root:

```sh
python3 cosimo/init-local.py
docker compose -f cosimo/compose.yaml up -d --build
docker compose -f cosimo/compose.yaml ps
```

`init-local.py` runs once and refuses to overwrite existing configuration.
Secrets live in ignored `cosimo/private/` (directory 0700, files 0600), excluded
from the Docker image. PostgreSQL has no published host port. The app listens
only at http://localhost:4010. Email delivery and optional hosted Intelligence
are disabled, registration is closed, and no social credentials ship with it.

Bootstrap the local operator and workspace once (safe to repeat):

```sh
set -a
. cosimo/private/operator.env
set +a
docker compose -f cosimo/compose.yaml exec -T \
  -e DJANGO_SUPERUSER_EMAIL -e DJANGO_SUPERUSER_PASSWORD \
  web python manage.py shell < cosimo/bootstrap.py
unset DJANGO_SUPERUSER_EMAIL DJANGO_SUPERUSER_PASSWORD
```

The local operator login is stored in `cosimo/private/operator.env`. Bootstrap
does not accept terms on anyone's behalf. Use the workspace's native calendar
for edits and scheduling. Dates are displayed in America/New_York; API times
are UTC.

```sh
docker compose -f cosimo/compose.yaml logs --tail 50 web worker
docker compose -f cosimo/compose.yaml stop
docker compose -f cosimo/compose.yaml up -d
```

Keep this deployment loopback-only. An always-on remote installation needs
the upstream production HTTPS configuration, a stable hostname, backups and
the matching OAuth callbacks. Do not expose `cosimo_local` settings publicly.
Mac scheduling depends on Docker running and the Mac remaining awake.

## Connect LinkedIn

The Cosimo Publishing LinkedIn app (266747924) was created on 18 November
2026 using the existing company page and approved logo. Share on LinkedIn and
OIDC sign-in are enabled; the callback below is registered and credentials
are saved in the private runtime configuration. Web and worker were recreated.
The first-login terms step is complete (observed in the local account record
and the browser on 18 November). Eliot Puplett’s personal profile is now
connected; the provider’s live profile endpoint independently matched the saved
identity. The token currently expires on 17 January 2027 at 23:22 UTC.

Personal posting uses the app's OIDC and Share products, with:

```text
PLATFORM_LINKEDIN_PERSONAL_CLIENT_ID=...
PLATFORM_LINKEDIN_PERSONAL_CLIENT_SECRET=...
http://localhost:4010/social-accounts/callback/linkedin_personal/
```

Put credentials in `cosimo/private/runtime.env`, register the exact callback
in the LinkedIn developer app, recreate web/worker, and connect through Social
Accounts. Verify the resulting identity. Do not infer comments or analytics
access from successful sign-in. The basic personal mode requires manual token
reconnection when it expires; it does not support the incoming inbox.

Company publishing/comments and expanded personal comments need the relevant
approved LinkedIn app and scopes. Its provider credentials use
`PLATFORM_LINKEDIN_COMPANY_CLIENT_ID` / `...CLIENT_SECRET`, with the additional
`/social-accounts/callback/linkedin_company/` callback. Validate granted scopes
in the actual app; record each account's usable capabilities separately.

Create a workspace API key allowlisted to the intended account with
`create_posts` and `upload_media`. Save the token in a private file. The handoff
does not require `publish_directly` and cannot schedule or publish. Scheduling
uses a second key; see the schedule section below.

## Direct edits and the Mac's one claim call — EXE-282, 8 December 2026

On a LinkedIn post's page the text is a box the owner edits in place, like a
tweet on the Tweets page: **Save edit** stores a `PostVersion` and sets the
text every platform version publishes, and **Cancel** puts the saved text back.
A direct edit doesn't go to the agent; a chat message still does. A direct
edit to a scheduled post keeps it scheduled (phase 4, below). A published post
can't be edited, and the box waits while the agent makes a change.

Saving a direct edit of a post or a tweet queues an `EditCheck` for that exact
text (`apps/review/edits.py`). The Mac review worker claims it, runs the checks
that need no model, and reports the warnings to `POST
/api/v1/review/checks/{id}/result`. Beside the box the page shows "Checking
your edit", "Checks pass", the warnings, or, after three minutes with no
report, "Not checked yet; the Mac is offline or busy". A warning never blocks
scheduling.

The worker claims every kind of job (chat, tweet, revision, check, and, since
phase 5, write) with one call, `POST /api/v1/review/jobs/claim` (`apps/review/jobs.py`): one call every 5
seconds, 720 an hour, under the key's 1,000. The three older claim calls still
work, and the worker uses them when the hub answers 404.

Deploy order: run migration `review.0007_edit_check` (it only adds a table),
deploy the hub, then update the content engine on the Mac. Either side can go
first: the old worker keeps using the older claim calls, and the new worker
falls back to them until the hub has the new call.

## Schedule replaces approval — EXE-282 phase 4, 8 December 2026

A **Schedule** button replaces "Approve and schedule" on LinkedIn posts and
"Approve and post" on tweets. It opens a `<details>` panel with no script. The
panel states the default in words and confirms it in one click, or takes a day
and time picked with native date and time inputs, in New York time.

- LinkedIn default: the time set for the post, or the next open slot on the
  next business day or later. Slots run Monday to Friday at 12:15 p.m. New
  York time, skip federal holidays, and allow one post a day. The same-day
  rule is gone. Scheduling order sets posting order.
- A picked time can be on any day, at least 10 minutes ahead. When another
  post holds that day, the panel names it and offers **Schedule anyway**.
- Tweet default: **Post immediately**. A picked time sets `Tweet.scheduled_at`.
  With an X account connected, the X API posts it at that time. In the Chrome
  fallback, the Mac can't claim it before its time.
- A scheduled item shows "Scheduled for Wednesday, 9 December at 12:15 p.m."
  with **Change time** and **Unschedule**. A direct edit keeps it scheduled and
  still runs the edit check. A change the agent makes through the chat returns
  it to review. Scheduled tweets stay editable until they post.
- The Scheduled page lists LinkedIn posts and tweets together, read-only, each
  linked to its review page. An alert at the top lists every post or tweet that
  failed to publish in the last 30 days, with its title, time, reason, and a
  review link, until it is scheduled again, unscheduled, or dismissed
  (`apps/review/failures.py`). The Scheduled nav item shows their count.
- The manual composer is removed: its pages, routes, and the template,
  Unsplash, Pinterest, and TikTok pickers. The models, migrations, and every
  service function that review, the publisher, the calendar, or the API uses
  stay. Every `/api/v1` route the Mac calls is unchanged.
- The hub chat: "approve" schedules at the default, "schedule ... for Friday at
  9" schedules at that time, and "unschedule" takes a post off the calendar
  (`POST /api/v1/review/chat/posts/{id}/schedule` and `.../unschedule`). The
  chat calendar lists `posting_days`. `apps/review/posting_days.py` is the only
  place that computes posting days; the content engine keeps no copy.
- The Ideas board shows its five columns only. Cards from the upstream
  "Unassigned" column show in Ideas; no data is deleted.

Deploy order: run migration `review.0008_tweet_schedule_and_dismissed_failure`
(it adds two nullable tweet columns, one status choice, and one table), deploy
the hub, then update the content engine on the Mac. Either side can go first:
with an older hub the engine's chat falls back to move and approve, and says
that unschedule needs the hub's update.

## One ideas queue for every format — EXE-282 phase 5, 8 December 2026

This section records the hub as of 8 December 2026. Since then each type has
its own Ideas board (EXE-328, 16 December), one daily 10:00 a.m. research
replaced the Sunday, 10:00 a.m., and 2:30 p.m. runs (EXE-330), the format
toggles on a card are gone, and tweets have no Ideas board (18 December; see
"Tweets have no Ideas board" below). The jobs, routes, and records described
here are unchanged.

The Sunday research and the 10:00 a.m. and 2:30 p.m. research send their ideas
to the same **Ideas** column. Each idea stores one research record
(`ReviewIdea.research`) with its `origin` (`weekly` or `daily`), the formats the
research suggests (`suggested_formats`: essay, linkedin, tweet), a one-line
reason (`formats_reason`), and the formats the owner ticked (`formats`). The
ticked formats start as the suggestion, without essay.

- Each card in Ideas shows its origin, its age, and its expiry, and three
  toggles: Essay, LinkedIn post, and Tweet. A toggle saves at once through
  HTMX, with no page reload (`ideas/<id>/formats/`). Essay is visible and
  disabled, labeled "Essays arrive in a later update". The research
  suggestion and its reason open under the toggles.
- A card with no format ticked can't move to **Write these**. The card goes
  back to Ideas and says "Tick a format before you move this card to Write
  these."
- A move to **Write these**, by a drag or from the chat, queues one
  `IdeaOutput` per ticked format (`apps/review/ideas.py`). A LinkedIn post
  queues a chat request, and the Mac writes it with the post writer, as
  before. A tweet queues a job of the kind `write` in the one claim call. The
  Mac writes it with the GPT tweet writer and the voice check, and sends it to
  `POST /api/v1/review/outputs/{id}/tweet`. It lands on the Tweets page with a
  link back to its idea.
- The card stays in **Writing** while any format is in progress, and moves to
  **Written** when every ticked format exists. A Written card links to each:
  "Open the post" and "Open the tweet".
- A format the Mac can't write shows "Not written:" with the reason in plain
  words and a **Try again** button (`ideas/<id>/outputs/<format>/retry/`). It
  doesn't stop the other format.
- A move to Ideas or Discarded, or the expiry, cancels the formats not yet
  started. A tweet finished for an idea discarded meanwhile is refused with
  409 and never reaches the Tweets page.
- The Sunday chat message says what each idea fits ("Fits a post and a
  tweet."). Each daily message lists one line per idea: "1. Title (fits a
  tweet)".
- A client that sends no origin or formats gets what it got before: a Sunday
  idea written as a LinkedIn post. `GET /api/v1/review/ideas` returns
  `formats`, and the chat calendar returns `idea_formats`. The Mac reads them
  to tell this hub from an older one.
- Tweets already on the Tweets page stay as they are.

Deploy order: run migration `review.0009_idea_formats_and_outputs` (four
nullable `ReviewIdea` columns and the `review_idea_output` table), then
`review.0010_idea_outputs_backfill`. The backfill marks every existing idea as
a Sunday LinkedIn idea, and gives each written or open idea its LinkedIn
output. It runs twice with no change, and it has no reverse step. Deploy the
hub, then update the content engine on the Mac. Either side can go first. An
older Mac never claims a `write` job, so a picked tweet waits as "Queued"
until the Mac updates. Against an older hub, the Mac's daily research writes
tweets to the Tweets page as before, and the worker claims without `write`.

## Show board — 8 December 2026

The **Show** page (`/workspace/<id>/create/review/show/`) holds every video for
the show: guest interviews and solo scripted videos. It sits after Tweets in
the left navigation. One board has nine columns, in order: Ideas, Reach out, In
conversation, Booked, Recorded, Editing, Review, Published, and Discarded.

- A card (`ShowCard`) shows its kind (Guest or Solo), its title, a summary, and
  its age. A click opens the card: the research, the links, and the draft. For
  a guest, the open card shows the role, why they draw viewers, the audience
  figures, the conversation, the claim to challenge, what they're promoting,
  the contact route, and the sources as plain links.
- The Mac submits cards with a stable key, such as `guest:helen-toner`. A
  repeat submit of a key changes nothing and makes no second card.
- A drag moves a card to the top of a column. The open card also has a
  **Stage** list that makes the same move.
- A move to **Reach out** queues one job (`ShowJob`): `outreach` for a guest
  (the outreach email draft) or `script` for a solo video. A move to
  **Recorded** queues `produce`. A second move queues nothing while a job of
  that kind is queued or claimed for the card. A move to **Discarded** cancels
  the card's queued jobs; a job the Mac has claimed runs to its end.
- The page loads its cards again every 30 seconds, so a draft or a job result
  appears with no reload.

The API, with the same key as the Ideas board (`apps/review/show.py`):

- `POST /api/v1/review/show/cards` with `{cards: [{key, kind, title, summary,
  details, links?}]}` puts cards in Ideas. It returns `{created, existing,
  cards}`. `details` is a structured record or text.
- `GET /api/v1/review/show/cards` returns `{cards, stages}`.
- `POST /api/v1/review/show/cards/{id}/update` with any of `{stage, summary,
  details, links, draft, note}` changes a card. A stage is a key (`reach_out`)
  or a label (`Reach out`), and it follows the same job rules as a drag.
- `POST /api/v1/review/show/jobs/claim` returns `{job: {id, kind, claim_token,
  card}}` or `{job: null}`. A claim lasts 30 minutes unless `claim_seconds`
  says otherwise; after that the job is handed out again.
- `POST /api/v1/review/show/jobs/{id}/done` with `{ok, note?, claim_token?}`
  ends the job. The note goes on the card. `ok: false` marks the job failed.

Show jobs have their own claim call. The one claim call for the review worker
(`/jobs/claim`) never returns one, so a Mac that doesn't run show jobs is
unaffected. Deploy order: run migration `review.0011_show_board` (two new
tables), then deploy the hub to web and worker.

## One research and argument file for every format — EXE-282 phase 6, 8 December 2026

Every format of one idea is written from one shared research and argument file
on the Mac: the idea's topic folder, named after the idea's ID. It holds
`topic.json`, the saved sources, and `argument.json` (the claim, the checked
facts and quotes, and the point of view). The hub stores the folder's path and
the argument step's state on the idea (`ReviewIdea.topic_folder`,
`argument_status`, `argument_reason`, `argument_at`), and on each output
whether it uses the shared file (`IdeaOutput.uses_argument`), which file it was
written from (`written_from`: argument or research), and the step it failed at
(`failed_step`).

- A pick of more than one format marks each output `uses_argument`. The
  post writer runs the argument step first and reports each state to
  `POST /api/v1/review/ideas/{id}/argument` (running, passed, failed, or
  missing). A Mac that sends `shared_argument: true` in the jobs claim gets no
  tweet that uses the argument while the idea's post is queued or writing and
  the argument hasn't passed. The card says "Waits for the sources and the
  argument." A tweet claimed before the argument exists gets a four-hour claim,
  because its own job runs the step.
- A failed gate fails every selected format with the gate's reason, writes one
  chat message, and leaves the card in Write these. **Try again** on any of
  them queues them all again, clears the gate's result, and makes one post
  request, so the argument step runs once more.
- A tweet-only pick doesn't use the argument: the Mac writes it from the
  idea's research record.
- **Also write as** appears on a written LinkedIn post's review page, on a
  written tweet's card, and on the idea's card in Written
  (`ideas/<id>/also/<format>/`). It lists the formats not yet written,
  Essay among them since phase 7. The chosen format is
  queued with `uses_argument`, and the card moves to Writing. A post still
  being written, or an item with no idea behind it, shows no action. The chat
  calls `POST /api/v1/review/chat/ideas/{id}/also`, and the chat calendar
  lists the tweets numbered in the Tweets page's order with their `idea_id`,
  so "turn tweet 3 into a post" names one idea.
- The post's page and the tweet's card link the idea's other formats ("Also
  written as: tweet"), or say that one is queued, being written, or not
  written, with the reason.

Deploy order: run migration `review.0012_idea_shared_argument` (seven nullable
columns, no data change; it follows `review.0011_show_board`). Deploy the hub, then update the content engine on the
Mac. Either side can go first. An older Mac never sends `shared_argument`, so
it claims the tweet at once and writes it from the research record, as in
phase 5. Against an older hub, the Mac's argument reports and the chat's
`also` action get 404: the Mac writes from the shared file all the same, and
the chat says the hub needs its update.

## Long-form essays — EXE-282 phase 7, 8 December 2026

Essays for Substack and Medium are the third format. Eliot's decisions of 8
December 2026: an essay uses the LinkedIn cartoon style and shares its cartoon
with the LinkedIn post that introduces it; essays go out on Wednesdays by
default; the Mac writes them on Monday, which gives two days of review; a post
and a tweet introduce each one. Publishing to Substack from Chrome and the
Medium import are phase 8.

- **The toggle.** Essay on an idea's card, or "Also write as: Essay", ticks
  and locks the LinkedIn post and the tweet with the note "The post and tweet
  introduce the essay". A pick with Essay queues one output, the essay. Its
  writer writes the two introduction pieces, so they have no outputs of their
  own. A post or a tweet already written from the idea stays as it is. A
  research suggestion of an essay isn't ticked for the owner.
- **The argument first.** Since 8 December 2026 an essay has no writing day.
  The pick queues the essay's argument at once, and the essay waits until
  Eliot approves it (see "An essay's argument" below). Only a Mac that sends
  `essays: true` in the jobs claim gets an essay.
- **The written essay.** The Mac submits the introduction post to the Review
  board as an item, then calls `POST /api/v1/review/outputs/{id}/essay` with the
  title, the subtitle, the Markdown body, the context (the argument and the
  sources), the cartoon's media ID, the post's ID, and the tweet. The hub stores
  an `Essay` (table `review_essay`) and adds the tweet to the Tweets page.
- **The introduction pieces need their own Schedule.** Publishing the essay
  approves neither the LinkedIn post nor the tweet (8 December 2026). Each
  posts only after Eliot presses Schedule on its own page: the post's item
  page or the tweet's card. Both hold `[ESSAY LINK]` where the essay's address
  goes; a tweet counts it as a 23-character link.
- **Schedule before the address.** Before the essay has its Substack address,
  Schedule records the press on the essay (`Essay.intro_post_scheduled_at`,
  `intro_tweet_scheduled_at`, and who pressed it) and the piece holds no slot.
  The panel names the default in words: "30 minutes after the essay is
  published" for the tweet, "the next open business-day slot after the essay
  is published" for the post. A picked day and time goes in
  `Essay.intro_post_at` or `intro_tweet_at`; a time before the essay's time is
  refused with "Pick a time after the essay's time". The piece reads
  "Scheduled: waits for the essay's address", with Change time and
  Unschedule. Unschedule clears the press and the picked time.
- **The Essays area.** A nav item between Ideas and LinkedIn posts, with a
  count of essays ready for review or ready to publish. `essays/` lists Writing,
  Ready for review, Scheduled, and Published. `essays/<id>/` shows the cartoon,
  the title, the subtitle, and the Markdown body in an editor with a live,
  sanitized preview (`apps/review/markdown.py` escapes every character before
  it adds a tag), Save edit and Cancel, the checks after a direct edit, one
  chat for changes that GPT makes, the sources and the argument, the
  introduction pieces with their states, and the Schedule panel. Each piece
  reads "Not scheduled", "Scheduled: waits for the essay's address", or
  "Scheduled for" its time once the essay has its address.
- **Direct edits and changes.** A direct edit keeps the schedule. The hub runs
  the checks that need no model at once and stores a done `EditCheck` with
  target `essay`: 1,000 to 3,000 words, a title of at most 14 words, a
  subtitle of 4 to 24 words, at most nine section headings, every number in
  the essay GPT wrote, in the argument, or in the approved argument, and a
  link to every source GPT linked. A change asked in the essay's chat goes to GPT on the Mac as the job
  kind `essay` and returns a scheduled essay to review. The Mac answers with
  `POST /api/v1/review/essays/{id}/changed` or `/change-failed`.
- **The schedule.** The default is the next Wednesday at 8:00 a.m. New York
  time that is at least 24 hours away and no other essay holds; a federal
  holiday is skipped. A picked time on a day another essay holds is refused.
  Change time and Unschedule work as for posts. Scheduled and published essays
  show on the Scheduled page.
- **The introduction pieces' times.** The tweet's default is 30 minutes after
  the essay's time. The post's default is the next open slot on a business day
  after it. A default follows the essay when it moves. A picked time stays; if
  the essay moves past it, the essay's page flags it in amber with "That's
  before the essay's time, so pick a later time".
- **Publishing.** At its time a scheduled essay is "Ready to publish". The
  Scheduled page's alert area and the essay's page show it ready to paste: the
  title, the subtitle, the body as rich text and as Markdown, each with a Copy
  button, and the cartoon to download. "Published at" takes the Substack
  address and an optional Medium address. Its button reads "Save the address".
  Saving the Substack address marks the essay published and puts the address
  in place of `[ESSAY LINK]` in both pieces. It schedules, through the normal
  Schedule path, only the pieces Eliot scheduled, at their picked or default
  times; a scheduled tweet whose default is less than 10 minutes away posts
  immediately, and a picked time that has passed leaves the piece in review. A
  piece he didn't schedule stays in review with the address and posts
  nothing; he schedules it on its page like any post or tweet. Phase 8 replaces the
  manual step with `POST /api/v1/review/essays/{id}/published`, which takes
  the same addresses and calls the same function.
- **The hub chat.** The chat calendar lists `essays`, with those being written.
  The chat calls `POST /api/v1/review/chat/essays/{id}/schedule` (with or
  without `at`), `/unschedule`, and `/change`.

Deploy order: run migration `review.0013_essays` (it follows
`review.0012_idea_shared_argument`): one table, `review_essay`, and three
nullable columns, `review_ideaoutput.not_before`, `review_ideaoutput.essay_id`,
and `review_editcheck.essay_id`, with no data change. Then run
`review.0014_essay_intro_schedule`: four nullable `review_essay` columns, the
time and the user of each introduction piece's Schedule press, with no data
change. Deploy the hub, then
update the content engine on the Mac. Either side can go first. An older Mac
never sends `essays`, so an essay waits in Writing until the Mac is updated,
and it never asks for the kind `essay`. Against an older hub, the Mac's claim
with the kind `essay` gets 422, and the Mac drops that kind for 10 minutes and
claims the rest; the older hub refuses an essay pick, as before.

## Essays on Substack and Medium — EXE-282 phase 8, 8 December 2026

The Mac publishes a scheduled essay on Substack through Eliot's signed-in
Chrome, checks the public page at the essay's time, and imports the essay into
Medium the next morning. Neither service has a publishing API the hub can use.
The content engine's `weekly-posts/README.md`, "Publishing essays", describes
the Mac's side, and its `runbooks/publish.md` lists each alert and what to do.

- **The jobs.** `review_essay_publish_job` holds one row per job, of four kinds:
  `substack-schedule` (Schedule), `substack-update` (Change time, Unschedule, a
  direct edit, or a chat change to a scheduled essay), `substack-verify` (the
  essay's time plus five minutes), and `medium-import` (one hour after the
  essay is published, `MEDIUM_IMPORT_DELAY`).
  `apps/review/essay_publishing.py` queues, claims, and ends them. One job
  runs at a time per essay; changes while one waits merge into one update, and
  a change made while the Mac runs a job queues one more update after it.
- **The claim.** The Mac's one claim call takes the kind `publish`, and its
  body `essay_publish` reports the Mac's settings: `substack_url`,
  `medium_account`, and `config_file`. The hub stores them in
  `review_essay_publish_setup` (on change, or every 10 minutes) and gives a
  `publish` job only to a Mac that names a publication. Without one, Schedule
  queues nothing, and the essay page says "Substack isn't set up on the Mac
  yet" with the file to edit.
- **The routes.** `POST /api/v1/review/essay-jobs/{id}/done` and `/fail` end
  a claimed job. For Substack, `done` carries the draft's address and the time
  Substack shows; a time more than a minute from the essay's time fails the job
  instead, and the page says what Substack holds. A check reports the public
  address through `POST /api/v1/review/essays/{id}/published` first: that call
  marks the essay published and releases the introduction pieces, and nothing
  else does. `GET /api/v1/review/essays/{id}/cartoon` gives the Mac the cartoon.
- **The essay page.** A "Substack and Medium" section shows the Substack state
  ("Scheduled on Substack for Wednesday, 16 December at 8:00 a.m." with the
  draft link, or "Updating Substack"), the Medium state, and the "Also publish
  on Medium" switch, on by default (`Essay.medium_enabled`, null means on).
  While Substack holds the essay at its time the state is "Publishing on
  Substack", and the paste-ready view folds under "Publish by hand instead".
- **Alerts.** A failed job shows on the Scheduled page and the essay page with
  the step it reached, the reason, its links, **Try again**, and **Dismiss**,
  and the chat posts the same sentence. A check that finds no live page runs
  three times, ten minutes apart, before "Substack didn't publish the essay at
  its time"; the pieces stay held, and the essay is "Ready to publish" by hand.
- **The hub chat.** Each essay in the chat calendar carries `substack`,
  `medium`, and `publishing_alerts`, for "is the essay on Substack?". "Try
  Substack again" calls `POST /api/v1/review/chat/essays/{id}/publishing-retry`;
  "don't put this essay on Medium" and "import the essay to Medium today" call
  `/chat/essays/{id}/medium` with `on` and `today`.

Deploy order: run migration `review.0015_essay_publishing` (it follows
`review.0014_essay_intro_schedule`): two tables, `review_essay_publish_job` and
`review_essay_publish_setup`, and three nullable `review_essay` columns,
`substack_draft_url`, `substack_scheduled_at`, and `medium_enabled`, with no
data change. Deploy the hub, then update the content engine on the Mac. Either
side can go first. An older Mac never sends `essay_publish`, so the hub queues
no Substack job and the essay page offers the manual handoff, as in phase 7.
When the Mac first names a publication, the hub queues Substack for each essay
already scheduled with no draft whose time is at least 30 minutes away
(`CATCH_UP_MARGIN`).
Against an older hub, the Mac's claim with the kind `publish` gets 422, and the
Mac drops that kind for 10 minutes; the older hub ignores `essay_publish`.

## An essay with a piece missing — EXE-282, 8 December 2026

A failed introduction post or tweet doesn't fail the essay. A live scratch run
wrote the essay, the post, and the cartoon, and then the tweet writer stopped:
three drafts failed the voice check.

- **The Mac sends what passed.** `POST /api/v1/review/outputs/{id}/essay`
  takes `missing`, a list of `{"piece": "post" or "tweet", "reason": "..."}`.
  A listed piece is left out: `tweet` is optional when it is listed, and a
  piece listed and sent too is refused. The essay output counts as written.
  The hub stores the reasons in `Essay.missing_pieces`, and the chat message
  says which piece wasn't written and why.
- **The essay page and the Ideas board.** The essay page lists the piece as
  "Tweet: not written. <reason>" with **Try again**. The Written card on the
  Ideas board shows the same line after the essay's line, with Try again
  (`composer:idea_piece_retry`). While the Mac works on it, both read "not
  written yet. Your Mac is writing it again from the essay's folder."
- **Try again.** It queues an `EssayPieceJob` (table
  `review_essay_piece_job`), which the Mac claims as the kind `piece` through
  the one claim call. The job carries the piece, the essay with its cartoon's
  media ID, and the idea. The Mac writes only that piece from the essay's
  folder: it reuses the saved essay and the hub's cartoon, and never rewrites
  the essay or redraws the cartoon. It answers with
  `POST /api/v1/review/essays/{id}/pieces/{job_id}/written` (the tweet, or the
  ID of the post it submitted) or `/failed` (the reason, which replaces the
  last one). A piece written after the essay has its address gets the address
  in place of `[ESSAY LINK]`. It waits for review; nothing is scheduled.
- **Scheduling and publishing.** The essay schedules and publishes with a
  piece missing. Saving the address, and the Substack and Medium steps of
  phase 8, skip the missing piece.
- **The chat.** "Write the essay's tweet again" is the action `essay_piece`,
  which calls `POST /api/v1/review/chat/essays/{id}/piece`. The chat's essay
  list carries `missing_pieces` and `pieces_writing`.

Deploy order: run migration `review.0016_essay_missing_pieces` (it follows
`review.0015_essay_publishing`): one table, `review_essay_piece_job`, and one
nullable column, `review_essay.missing_pieces`, with no data change. Deploy the
hub first, then update the content engine on the Mac. The hub first is the
safe order: an older Mac never sends `missing` and never asks for the kind
`piece`, so nothing changes until the Mac updates. A Mac updated first sends
`missing` to an older hub, which answers 422; the Mac then sends the essay
again without the list. An older hub takes an essay with no post that way. It
refuses an essay with no tweet, because its route requires the tweet, so that
output fails with "this hub needs its update to take an essay without its
tweet". An older hub also answers 422 to the kind `piece`, and the Mac drops
that kind for 10 minutes.

## An essay's argument — EXE-282, 8 December 2026

An essay is written in two stages (`apps/review/essay_arguments.py`). Eliot's
decisions of 8 December 2026: Monday is no longer a gate; posts and tweets that
don't introduce an essay keep the automatic shared argument; a pick isn't
approval, and approving the argument isn't approval to publish.

- **The draft.** A pick with Essay ticked queues the essay output and an
  `EssayArgument` (table `review_essay_argument`) at once, on any day. The Mac
  claims it through the one claim call as the kind `argument` with `action`
  `draft`; the job carries the argument, the essay output, and the idea with
  its research, and the claim lasts four hours. GPT drafts the claim, the
  opening story, the points in order with the evidence for each and its
  source, the strongest counterargument and the answer to it, and the ending.
  The Mac checks each quote on its page and answers with
  `POST /api/v1/review/essay-arguments/{id}/drafted` (`text` in Markdown,
  `structured`, and `context` with the sources) or `/fail` with the reason.
- **The page.** `essays/arguments/<id>/` shows the argument in an editor with
  a live, sanitized preview, Save edit and Cancel, the hub's checks after a
  direct edit (a dropped section, a number that isn't in GPT's draft or its
  sources), one chat for changes, every version with Restore, the sources, and
  **Approve argument**. Its states: "Argument being drafted", "Argument
  ready", "Being revised", "Argument approved, essay being written", "Essay
  written", and "Argument not drafted". The Essays list shows each argument
  under "Arguments and essays being written", and the nav counts an argument
  that is ready.
- **Versions.** `review_essay_argument_version` holds GPT's draft, each direct
  edit, each revision, and each restore. Restore makes an earlier version the
  present text as a new version.
- **A change.** A message in the argument's chat sets the state to "Being
  revised". The Mac claims it as the kind `argument` with `action` `revise`:
  the job carries the present text, Eliot's direct edits included, and the
  change. It answers with `/revised` (the text and a reply that says what
  changed) or `/fail`, which keeps the text and shows the reason.
- **Approval.** Approve argument records `approved_at` and who approved it.
  Only then can the essay output be claimed as a `write` job, which carries
  `essay_argument`: the approved text. Approval schedules nothing. An essay
  that fails after approval is written again from the same argument.
- **A failed draft.** `/fail` on a draft fails the argument and the essay
  output (`failed_step` `essay_argument`). The card reads "Argument not
  drafted: <reason>" with Try again, and so does the argument's page. Try
  again drafts it again.
- **The board and the essay.** The essay's line on its card reads "Argument
  ready for you." with "Open the argument", and follows the other states. The
  card stays in Writing until the essay is written. After the essay arrives,
  its page keeps the approved argument, folded.
- **The chat.** "Approve the argument for 3" calls
  `POST /api/v1/review/chat/essay-arguments/{id}/approve`, and a change asked
  in the workspace chat calls `/chat/essay-arguments/{id}/change`. The chat's
  essay list gives each essay being written its `argument_id`,
  `argument_state`, and `argument_url`.

Deploy order: run migration `review.0018_essay_argument` (it follows
`review.0017_show_followup_prepare_share_jobs`). It adds two tables and changes
no column, so the code before it runs unchanged. Deploy the hub, then update
the content engine on the Mac. An essay queued before the update gets its
argument the first time the Mac asks for the kind `argument`. Until the Mac
updates, it never asks for that kind, and the hub gives it no essay to write,
because no argument is approved.

## Tweets have no Ideas board — 18 December 2026

Founder Thoughts, Essays, and LinkedIn posts each have an Ideas board. Tweets
don't. Since 17 December the Mac sends finished tweets straight to the Tweets
page, so the Tweets Ideas board held nothing to pick.

- **Navigation.** The Tweets item in the left navigation opens the Tweets page
  and stays highlighted on the Replies tab. The Tweets area has three tabs:
  Founder prompts, Review, and Replies.
- **The old address.** `ideas/tweets/` redirects to the Tweets page
  (`composer:ideas_tweets_gone`), so saved links still work.
- **Tweet is still a format.** "Write 3 as a tweet" in the chat, "Produce
  tweet" on a written post, a Founder Thought, and an essay's introduction
  tweet all work as before, and each tweet arrives on the Tweets page. A pick
  that names only a tweet leaves the idea's card where it is on its own board.
- **The idea link.** A tweet's card links the home board of its idea. When the
  idea's own type is a tweet, the card names the idea without a link.
- **The tweet on the idea's card.** The card on the idea's own board shows the
  tweet written from it: queued, being written, written with "Open the tweet",
  or not written with the reason and **Try again**. No other page offered
  Try again for a tweet named in the chat after the board went.
- **Records.** No idea or tweet is deleted and there is no migration. An idea
  whose type is `tweet` stays in the database and in `GET /ideas`, so research
  doesn't return it again. It shows on no board, and the daily clearing treats
  it like any other idea.
- **No tweet ideas.** `POST /ideas` refuses an idea whose `pipeline` is
  `tweet` with 422. An idea that suggests only a tweet goes on the LinkedIn
  posts board. The editor's Type select offers no Tweet and refuses one. A
  board request, a new card, a move, or a retry that names `pipeline=tweet` is
  handled as the LinkedIn posts board's. `GET /ideas` and the chat's idea
  records list `columns` for the three boards only; a tweet's state is in
  `outputs`.
- **The one tweet idea left.** An answer on the Questions page that suits a
  tweet makes an idea whose type is `tweet` (`founder_cards.placed`). The
  Questions page shows its progress and its Try again, and the tweet arrives
  on the Tweets page. The 70 daily tweet ideas from before 17 December 2026
  also keep the type.
- **Produce on a tweet's card.** "Produce LinkedIn post" on the card of a
  tweet whose idea is a LinkedIn idea moves the idea's card from Ideas to
  Write these on its own board.
- **Removed.** The `backfill_idea_pipelines` command, which ran once on
  16 December 2026 and has no rows left to set; the `-am`, `-pm`, and
  `-tweets` batch names in the chat message; the "A tweet idea has no Ideas
  board, so pick it here." wording; the daily research's default of a tweet.
- **Rows left behind.** `python manage.py delete_tweet_leftovers` reports, and
  with `--apply` deletes, two classes of row: tweet ideas the daily clearing
  took more than 30 days ago with nothing written from them (`--ideas`), and
  discarded tweets older than 14 days that no idea or essay links
  (`--tweets`, `--older-than`). It changes nothing without `--apply`.
- **Code.** `BOARD_PIPELINES`, `clean_pipeline`, `board_url`, `_adopt_home`,
  `move`, `produce`, `submit_batch`, `card_view`, and `digest` in
  `apps/review/ideas.py`; `_board_pipeline` and `tweets_ideas_gone` in
  `apps/composer/views.py`.
- **Tests.** `test_navigation.py`, `test_shared_argument.py`,
  `test_idea_pipelines.py`, `test_idea_formats.py`, and
  `test_founder_cards.py` in `apps/review/tests/`.

## Replies to larger accounts' posts — EXE-332, 17 December 2026

The **Replies** tab of the Tweets area holds about five funny replies a day to
posts by larger accounts. You copy each reply and post it on X yourself. The
hub never posts, likes, follows, or quotes for a reply.

- **The model.** `Reply` is separate from `Tweet`. It has no link to a hub post,
  the publish engine, or the Mac's tweet posting job, so no posting path can
  pick it up. The Mac's only job for a reply is a rewrite, as the kind `reply`
  in the one claim call. A Mac gets that kind only when it names it.
- **The card.** It shows the author and handle, the whole post and the post it
  quotes, the post's age, likes, replies, and views, then a Context section
  (what the post is about, why the reply is funny, and any fact with its source
  link). The reply is in an editable box that saves by itself. The card has up
  to two other takes, **Copy**, **Open post on X**, **Posted**, **Skip**, and
  the change box. Copy takes the text as it reads in the box, including an edit
  that has not saved yet. Neither Copy nor Open post on X marks the reply posted.
- **Open list.** A reply you haven't acted on leaves the open list after 24
  hours and appears under **Earlier, not acted on**. Nothing is deleted.
- **Limits.** One reply to a post, and one reply to an account per New York day.
  The hub refuses a second one and says why.
- **Reading posts.** `POST /api/v1/review/replies/read-posts` (scope `submit_content`) reads recent original
  posts of groups of handles through the connected X account, using the existing token refresh helper. One search
  covers many accounts: `(from:a OR from:b ...) -is:reply -is:retweet`, packed up to 500 characters (docs.x.com
  allows 512), `sort_order=relevancy`, and a `start_time` window. Each group (a tier) is its own search, so busy
  accounts can't fill another tier's results. A post's `author_id` is free, and the `XUserId` table maps it to a
  handle. One `users/by` lookup fills the table for the handles that have no row. A quoted post is fetched by id,
  for kept posts only, up to 10 a request. The call returns the whole post text, the time, public metrics, the
  quoted post's text, and `reply_settings`. It drops posts that don't accept replies from everyone and posts in
  `seen_ids`. The search names post fields both the usual way (`note_tweet`, `referenced_tweets`) and the way
  docs.x.com does (`note_post`, `referenced_posts`): X answers an unknown field with 400 and no bill, so the
  client tries the second set after a 400 and keeps the one that worked.
- **Cost.** X bills $0.005 for each post it returns and $0.010 for each user it returns (docs.x.com, Pricing).
  The hub counts every read per New York day in `XReadUsage`, with a user read as 2, and a ceiling of 120
  (`reply_reads.DAILY_READ_CEILING`). It adds a call's worst case before the call and replaces it with the number X
  returned after. Concurrent calls wait on a row lock. A slot of 40 reads is three searches of 10 and up to 10 quoted
  posts. The most the hub spends on these reads in a day is 120 x $0.005 = **$0.60**. The first call also looks up
  the account ids: 31 handles x $0.010 = $0.31, one time, counted as 62 of that day's 120.
- **API.** `POST /replies` (submit), `GET /replies`, `POST /replies/claim`,
  `POST /replies/{id}/rewritten`, and `POST /replies/{id}/rewrite-failed`.
- **Deploy.** Run migration `review.0026_replies` (two new tables, no change to
  an existing one), then deploy the code. An older Mac never sends the kind
  `reply`, and an older hub answers 422 to it, which the Mac's worker handles.
- **Tests.** `apps/review/tests/test_replies.py`.

## Content-engine handoff

```sh
node cosimo/content-handoff.mjs prepare \
  --manifest /absolute/path/to/delivery.json \
  --speaker 'Speaker name' --out cosimo/private/bundle.json

node --dns-result-order=ipv4first cosimo/content-handoff.mjs import \
  --bundle cosimo/private/bundle.json --url http://localhost:4010 \
  --token-file cosimo/private/api-token --account ACCOUNT_UUID \
  --journal cosimo/private/handoff-journal.json
```

Preparation verifies the original text/cartoon hashes and preserves the source
ID, speaker, title, caption, links and alt text. Import creates **drafts only**.
It uploads media through the native API, reads back the saved draft, and stores
the resulting IDs in an atomic local journal. Repeat imports reuse those IDs;
changed source versions require editing the existing draft rather than making
a duplicate. Preserve the journal in backups. Use one journal per hub/account.

This bridge is retired. Posts reach the Review board from the content engine,
and Schedule there puts them on the calendar: a post with no set time goes into
the next open Monday-to-Friday 12:15 p.m. slot, on the next business day or
later (`apps/review/posting_days.py`). The description below records how the retired
bridge worked.

Preparation also assigns each pick its planned publishing day: picks in order
go to Tuesday, Wednesday and Thursday of the delivery week at 12:15 p.m.
America/New_York (DST-aware). Override the weekday offsets with `--days 1,2,4`
(0 is Monday). The planned time is stored in the bundle, the draft's internal
notes and the journal entry. Import still creates drafts only; after Eliot's
Monday batch approval, schedule each draft natively for its recorded `plannedAt`.
A replayed import of an existing source ID reuses its draft. A changed source
version returns `source_changed` for that ID and continues with the others; it
never overwrites the native draft or creates a second one. Version identity
uses the text, image and visible fields, not local file paths or planning fields.

An unresolved request older than 23 hours, a changed credential during an
unresolved import, or a missing saved draft stops the bridge for reconciliation.
Upstream's replay cache expires after 24 hours. A leftover `.lock` file must be
removed only after confirming the recorded process is no longer running.

### Schedule the approved batch — 22 November 2026

After Eliot approves the Monday batch, `schedule` moves each approved, imported
draft to its recorded `plannedAt`. It needs an approval record and a separate
key with `create_posts` and `publish_directly`. The draft-only import key
cannot schedule; the rehearsal proves that refusal.

```sh
node cosimo/content-handoff.mjs schedule --bundle cosimo/private/weekly-bundle-DATE.json \
  --approval cosimo/private/approval-DATE.json \
  --url https://publisher-web-production-e78fb5fd.up.railway.app \
  --token-file cosimo/private/api-token-schedule --account ACCOUNT_UUID \
  --journal cosimo/private/handoff-journal.json
```

The approval record holds `date`, `approvedBy`, `approvedAt`, `evidence` and
the approved `sourceIds`. For each post the step reads the hub first:

| Hub state | Result |
|---|---|
| Draft, never scheduled by this step | Scheduled at `plannedAt`, then read back |
| Scheduled at `plannedAt` | `scheduled` or `scheduled_in_hub`; no change |
| Scheduled at another time | `rescheduled_in_hub`; no change |
| Draft after this step scheduled it | `withdrawn_in_hub`; no change |
| Published or any other state | Reported; no change |
| `plannedAt` less than 10 minutes away | `planned_time_passed`; stays a draft |

It never edits a caption, image or alt text, so a hub edit always stands. A
refused request clears its journal marker. A request with no response leaves
`schedule_unconfirmed` for a check of the hub audit log.

The hosted key `Cosimo weekly scheduling` was issued on 22 November after a
hash-verified backup (`snapshots/20261122T202452Z/`). Its token is only in
ignored `cosimo/private/api-token-schedule`. Its hash is in the database, so
hosted backups carry the key record but not the token.

### Rehearse the weekly handoff

```sh
python3 cosimo/rehearse-weekly-handoff.py DOWNLOADED_BACKUP \
  "$HOME/Library/Application Support/cosimo-content/weekly/2026-11-16/delivery.json" \
  NEW_PRIVATE_EVIDENCE_DIRECTORY
```

The script restores a downloaded hosted backup into disposable PostgreSQL on an
internal Docker network with no internet route. It starts one web process, no
worker, and a loopback-only proxy. It issues disposable keys and runs `prepare`,
`import` and `schedule` through 16 checks: published history reimports as
existing records, three drafts carry the cartoon and alt text, a repeat import
creates nothing, a hub edit survives a changed source, the import key cannot
schedule, approved drafts land at Tuesday to Thursday 12:15, reruns change
nothing, hub moves and withdrawals stand, a published post joins its source ID
in the measurement reader, and published history stays unchanged. It removes
every container and network afterwards.

Passed on 22 November against `snapshots/20261121T233230Z/`: 16 of 16 checks,
disposable resources removed. Receipt:
`cosimo/private/rehearsal-2026-11-22-v4/verification.json`.

Calendar migration is a separate next step. Do not import already-published
history as new drafts. Current weekly production and manual posting continue
until the real account and publishing path are verified.

## Verification and remaining work

The local HTTP/PostgreSQL integration check ran successfully on 18 November:

```sh
docker compose -f cosimo/compose.yaml exec -T web python manage.py check
docker compose -f cosimo/compose.yaml exec -T web python manage.py shell < cosimo/verify-api.py
```

Verified: media upload, forced database-finalization failure rollback, replay,
concurrent duplicate prevention, changed-body rejection, native schedule and
cancel, real connector import/readback, persistent-journal reuse after server
cache expiry, changed-version rejection, and invalid authentication rejection.
It uses a disposable workspace against the running service and real PostgreSQL,
cleans its data, and makes no social platform calls. No end-to-end platform
tests were run. Browser visual verification was unavailable.

Completed since the initial integration check: personal OAuth connection, live
profile identity verification, and the real-account written/still draft import.
The requested OAuth scope set is `openid profile email w_member_social`; the
connection record reports no missing scopes, which is not proof of every
LinkedIn capability.

Remaining: actual timed publication, always-on hosting and off-machine backup;
complete historical platform reconciliation; comments/analytics capability verification.
The first approved immediate publication and current three-post queue reconciliation
are complete (see the current checkpoint above). Selection and local
installation do not establish that those steps work.

## Ownership, costs and updates

Both evaluated cores use AGPL-3.0. Keep [LICENSE](../LICENSE) and notices. When
running a modified version for network users, provide the corresponding source
as required by AGPL. The public Cosimo fork can carry our modifications;
deployment secrets and private content do not belong in it. No mandatory
vendor software subscription is required for the selected core capabilities.
Optional hosted Intelligence is disabled. Hosting/storage, external models and
platform services may have separate costs; no paid services were purchased.

Keep `upstream` pointing at BrightBean and `origin` at the Cosimo fork. Changes
are on `cosimo/adoption`. Before upgrading, back up the database, media and
private configuration/journals, fetch upstream, review migrations and merge on
a new branch. Rebuild and run the integration check before switching the
running instance. Keep the old image and backup until the upgrade is verified;
schema changes may require restoring the database, not merely an old image.
The source revision is pinned here; upstream's base-image tags and Python
dependency ranges can change on rebuild. Record the installed image/dependency
snapshot separately when promoting to remote production.

There is no second scheduler or inbox in this fork. The custom additions are
the local deployment, draft bridge, integration check, and transactional fix
that commits post creation and its replay response together.

## Cosimo interface — 18 November 2026

The local fork now uses the website’s light theme: warm cream, Cosimo purple,
Space Grotesk body type, EB Garamond headings, IBM Plex Mono labels, and the
orbital mark. The shared shell, login, page titles and calendar controls are
branded Cosimo Publishing. The theme lives in `static/cosimo/publishing.css`;
upstream styles remain separate. Website fonts are bundled with their OFL
licences. Source/licence attribution remains visible in the application.

This is the AGPL-3.0 self-hosted code, not a signup to BrightBean’s hosted
service. The upstream first-login service-terms screen links directly to the
vendor’s terms; that UI is distinct from the software licence. Its wording now
identifies that distinction. This change did not accept or bypass any terms,
change posting permissions, or connect/publish to a social account.

Verification: Docker/Tailwind/static-assets build, Django system check and all
250 templates compiled. The real publishing workspace was inspected in Chrome.
Further visual checks stopped when the browser switched to Eliot’s meeting;
no meeting controls were touched. Dark-theme adaptation and deeper workflow
redesign are not part of this first visual pass.


## Connected account and draft handoff — 18 November 2026

The native OAuth flow returned “Connected Eliot Puplett successfully.” A later
read-only call to LinkedIn’s profile endpoint confirmed the same name and
platform ID as the saved account. Account UUID:
`b31e1e8c-9d30-4307-8462-968d66ba7b9c`.

Historical 18 November import: the three weekly outputs entered as unscheduled drafts.
Current state: pick 3 is published; picks 1 and 2 remain drafts.

| Source ID | Hub draft ID |
|---|---|
| `weekly:2026-11-16:1` | `1d7d7aea-00c4-4577-8fa5-95cd8761f3e0` |
| `weekly:2026-11-16:2` | `cb1658bd-60fc-41c9-99f6-4c4caf00f376` |
| `weekly:2026-11-16:3` | `ab28de8a-fbe8-477c-bafa-ce822ff77987` |

Saved captions and original PNG files match their source SHA-256 hashes. All
three media assets finished processing at 1254×1254. Every platform record
remains a draft, with no scheduled or published timestamp. Repeating the import
returned all three existing IDs without creating duplicates. This is a data
handoff verification, not editorial approval or evidence of public publication.

The private handoff key grants only `create_posts` and `upload_media` for this
account. Its token and replay journal remain in `cosimo/private/`. The Mac’s
Node resolver selected IPv6 for `localhost`, while Docker binds IPv4 only;
use the documented `--dns-result-order=ipv4first` option. The first failed
connection occurred before any import write.

A private local snapshot of PostgreSQL, media, runtime configuration and the
handoff files is in `cosimo/private/backups/20261118T232643Z`. Both archive
indexes were readable. The [restore rehearsal](restore-rehearsal.md) subsequently
passed on 20 November: a disposable, externally disconnected PostgreSQL restored
95 tables, six media files and three encrypted values; all three weekly drafts
matched the saved source and stayed unchanged in the live instance. Off-machine
backup and recovery of later changes remain outstanding. Do not commit or upload
this snapshot to the public fork.

### Always-on deployment preparation

The website checkout contains a Railway deployment configuration, and this
fork includes an upstream `railway.toml` and `render.yaml`. That does not prove
access to an existing hosting account or spare hosting capacity. No new cloud
resources or paid plan were created during local setup.

For a remote deployment, reuse the production Django settings, run migrations,
run web and worker continuously against one PostgreSQL database, and configure
shared object storage for media. Keep email delivery and hosted Intelligence
disabled until deliberately configured. Preserve the existing encryption keys
when migrating the database so stored OAuth tokens remain readable. Disable
public signup, set the exact allowed HTTPS hostname/CSRF origin, and register
its LinkedIn callback before switching the content handoff. Keep the local
instance unscheduled during migration so only one worker owns live publishing.

The upstream Render blueprint’s `plan: free` is not a verified current hosting
quote. Railway’s current pricing is usage-based; its free plan has sleeping
services and limited monthly credit. Confirm account access, an agreed spending
limit, persistent storage and backups before choosing a production deployment.
References: https://docs.railway.com/pricing and
https://docs.railway.com/pricing/free-plan.
