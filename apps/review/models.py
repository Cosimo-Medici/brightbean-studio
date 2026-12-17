"""Review and rework models.

An item is a ``composer.Post``. Producers on the owner's Mac submit items
through ``/api/v1/review/``; the owner reviews them on the LinkedIn posts page, sends
targeted feedback, and approves per item or per platform version.

Models:
    ReviewItem - Producer details for one Post (type, producer, source ID, sources).
    RevisionRequest - One piece of targeted feedback, queued for a producer to claim.
    FeedbackRule - Standing feedback that every claim for a type and producer receives.
    ReviewIdea - Research details for one researched ``composer.Idea`` on the Ideas board, and its formats.
    IdeaOutput - One format (LinkedIn post, tweet, essay, or video script) written from one idea.
    ThoughtScript - The short-video script written for a Founder Thought, with its recording and edited video.
    Tweet - One tweet for the owner's X account, reviewed on the Tweets page.
    Essay - One long-form essay for Substack and Medium, reviewed on the Essays page.
    EssayPublishJob - One browser job the Mac runs for an essay on Substack or Medium (phase 8).
    EssayPublishSetup - The Substack and Medium settings the Mac reports in its claim call (phase 8).
    EditCheck - The checks the Mac runs on a text the owner edited in place.
"""

import uuid

from django.conf import settings
from django.db import models
from django.utils import timezone

# Display labels for the content types producers send. The field accepts any
# short slug so a new producer type works before it has a label here.
CONTENT_TYPE_LABELS = {
    "text_post": "Text post",
    "image_post": "Image post",
    "document": "Document",
    "video": "Video",
    "clip": "Clip",
    "newsletter": "Newsletter",
}


def content_type_label(slug: str) -> str:
    return CONTENT_TYPE_LABELS.get(slug, (slug or "Post").replace("_", " ").capitalize())


def _clock(seconds) -> str:
    seconds = int(float(seconds or 0))
    return f"{seconds // 60}:{seconds % 60:02d}"


def target_label(target: dict) -> str:
    """Plain-English description of a revision target, for threads and claims."""
    kind = (target or {}).get("kind", "whole")
    if kind == "text":
        excerpt = target.get("excerpt", "")
        return f'Text "{excerpt[:80]}{"…" if len(excerpt) > 80 else ""}"'
    if kind == "page":
        return f"Page {target.get('page')}"
    if kind == "video_range":
        return f"Video from {_clock(target.get('start_seconds'))} to {_clock(target.get('end_seconds'))}"
    if kind == "image":
        return "An image"
    if kind == "platform":
        return "A platform version"
    return "Whole item"


class ReviewItem(models.Model):
    """Producer details for one Post. One row per item; the Post holds the content."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey(
        "workspaces.Workspace",
        on_delete=models.CASCADE,
        related_name="review_items",
    )
    post = models.OneToOneField(
        "composer.Post",
        on_delete=models.CASCADE,
        related_name="review_item",
    )
    content_type = models.CharField(max_length=32, db_index=True)
    producer = models.SlugField(max_length=64, db_index=True)
    producer_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="produced_review_items",
    )
    source_id = models.CharField(max_length=255)
    run_folder = models.CharField(max_length=1024, blank=True, default="")
    sources = models.JSONField(default=list, blank=True, help_text="List of {label, url, quote}.")
    captions_vtt = models.TextField(blank=True, default="", help_text="WebVTT captions for a video item.")
    thumbnail = models.ForeignKey(
        "media_library.MediaAsset",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="review_thumbnails",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "review_item"
        constraints = [
            models.UniqueConstraint(fields=["workspace", "source_id"], name="uniq_review_item_ws_source"),
        ]

    def __str__(self):
        return f"ReviewItem({self.content_type}, {self.producer}): {self.source_id}"

    @property
    def content_type_label(self):
        return content_type_label(self.content_type)


class RevisionRequest(models.Model):
    """Targeted feedback on an item, queued until a producer claims and answers it."""

    class Status(models.TextChoices):
        QUEUED = "queued", "Queued"
        CLAIMED = "claimed", "Claimed"
        DONE = "done", "Done"
        FAILED = "failed", "Failed"

    OPEN_STATUSES = (Status.QUEUED, Status.CLAIMED)

    class TargetKind(models.TextChoices):
        WHOLE = "whole", "Whole item"
        TEXT = "text", "Selected text"
        IMAGE = "image", "An image"
        PAGE = "page", "A page"
        PLATFORM = "platform", "A platform version"
        VIDEO_RANGE = "video_range", "A video time range"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    post = models.ForeignKey(
        "composer.Post",
        on_delete=models.CASCADE,
        related_name="revision_requests",
    )
    platform_post = models.ForeignKey(
        "composer.PlatformPost",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="revision_requests",
    )
    target = models.JSONField(default=dict, help_text="{kind, ...} — see TargetKind.")
    body = models.TextField()
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.QUEUED)
    comment = models.ForeignKey(
        "approvals.PostComment",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="revision_requests",
        help_text="The thread comment that carried this feedback.",
    )
    claim_token = models.UUIDField(null=True, blank=True)
    claimed_at = models.DateTimeField(null=True, blank=True)
    claim_expires_at = models.DateTimeField(null=True, blank=True)
    claim_count = models.PositiveIntegerField(default=0)
    result_version = models.ForeignKey(
        "composer.PostVersion",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="revision_requests",
    )
    failure_reason = models.TextField(blank=True, default="")
    completed_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="revision_requests",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "review_revision_request"
        ordering = ["created_at"]
        indexes = [
            models.Index(fields=["status", "created_at"], name="idx_revision_status_created"),
        ]

    def __str__(self):
        return f"RevisionRequest({self.status}) on {self.post_id}"

    @property
    def is_open(self):
        return self.status in self.OPEN_STATUSES

    @property
    def target_label(self):
        return target_label(self.target)


class FeedbackRule(models.Model):
    """Standing feedback for a content type and producer. Blank type or producer means all."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey(
        "workspaces.Workspace",
        on_delete=models.CASCADE,
        related_name="feedback_rules",
    )
    content_type = models.CharField(max_length=32, blank=True, default="")
    producer = models.SlugField(max_length=64, blank=True, default="")
    text = models.TextField()
    source_revision = models.ForeignKey(
        RevisionRequest,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="rules",
    )
    active = models.BooleanField(default=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="feedback_rules",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "review_feedback_rule"
        ordering = ["-created_at"]

    def __str__(self):
        return f"FeedbackRule({self.content_type or 'any'}, {self.producer or 'any'})"


class WorkspaceChatRequest(models.Model):
    """One message in the workspace chat, queued until the Mac worker claims and answers it.

    The workspace chat runs the whole hub: it creates, moves, edits, approves,
    and removes posts. The worker on the owner's Mac reads the message and the
    calendar, then calls the ``/api/v1/review/chat/`` actions as the person who
    sent it.
    """

    class Status(models.TextChoices):
        QUEUED = "queued", "Queued"
        CLAIMED = "claimed", "Claimed"
        DONE = "done", "Done"
        FAILED = "failed", "Failed"

    OPEN_STATUSES = (Status.QUEUED, Status.CLAIMED)

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey(
        "workspaces.Workspace",
        on_delete=models.CASCADE,
        related_name="chat_requests",
    )
    body = models.TextField()
    page_path = models.CharField(max_length=1024, blank=True, default="", help_text="The page it was sent from.")
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.QUEUED)
    claim_token = models.UUIDField(null=True, blank=True)
    claimed_at = models.DateTimeField(null=True, blank=True)
    claim_expires_at = models.DateTimeField(null=True, blank=True)
    claim_count = models.PositiveIntegerField(default=0)
    failure_reason = models.TextField(blank=True, default="")
    completed_at = models.DateTimeField(null=True, blank=True)
    # Set when the owner moved an idea to the "Write these" column. The worker
    # writes a post from that idea without planning the message first.
    idea = models.ForeignKey(
        "composer.Idea",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="write_requests",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="chat_requests",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "review_chat_request"
        ordering = ["created_at"]
        indexes = [
            models.Index(fields=["workspace", "status", "created_at"], name="idx_chat_request_ws_status"),
        ]

    def __str__(self):
        return f"WorkspaceChatRequest({self.status})"

    @property
    def is_open(self):
        return self.status in self.OPEN_STATUSES


class WorkspaceChatMessage(models.Model):
    """One bubble in the workspace chat: the owner's message or the agent's reply."""

    class Role(models.TextChoices):
        USER = "user", "You"
        AGENT = "agent", "Agent"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey(
        "workspaces.Workspace",
        on_delete=models.CASCADE,
        related_name="chat_messages",
    )
    role = models.CharField(max_length=8, choices=Role.choices)
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="chat_messages",
    )
    body = models.TextField()
    request = models.ForeignKey(
        WorkspaceChatRequest,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="messages",
    )
    # An agent message that changed posts. The calendar and the board reload when one arrives.
    changed = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "review_chat_message"
        ordering = ["created_at"]
        indexes = [
            models.Index(fields=["workspace", "created_at"], name="idx_chat_message_ws_created"),
        ]

    def __str__(self):
        return f"WorkspaceChatMessage({self.role})"


class ReviewIdea(models.Model):
    """Research details for one idea that an agent on the Mac put on the Ideas board.

    The ``composer.Idea`` holds the card: its title, its text, and its column.
    This row holds what the writer needs: the research behind the idea, and the
    source ID that keeps a repeat submit from making a second card.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey(
        "workspaces.Workspace",
        on_delete=models.CASCADE,
        related_name="review_ideas",
    )
    idea = models.OneToOneField(
        "composer.Idea",
        on_delete=models.CASCADE,
        related_name="review_idea",
    )
    source_id = models.CharField(max_length=255)
    batch = models.CharField(max_length=64, db_index=True, help_text="The run that found it, such as 2026-12-07.")
    number = models.PositiveIntegerField(default=0, help_text="Its place in the batch, from 1.")
    research = models.JSONField(default=dict, blank=True, help_text="The topic as the researcher returned it.")
    # How long the idea stays current, as the research set it (EXE-282). All
    # empty for an idea that doesn't go stale. The columns are nullable so the
    # migration can run before the code that writes them.
    news_date = models.DateField(null=True, blank=True, help_text="The date of the event the idea depends on.")
    expires_on = models.DateField(
        null=True,
        blank=True,
        help_text="The last day the idea is current, in New York time. Empty if it never goes stale.",
    )
    expires_reason = models.TextField(null=True, blank=True, help_text="Why the idea goes stale on that date.")
    expired_at = models.DateTimeField(
        null=True, blank=True, help_text="When the hub moved the idea from Ideas to Discarded because it expired."
    )
    restored_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the owner moved the expired idea out of Discarded. It doesn't expire again.",
    )
    # One ideas queue for every format (EXE-282 phase 5). Nullable so the
    # migration can run before the code that writes them. Empty means the
    # defaults of ``ideas.py``: an idea from the retired Sunday research, suggested and selected as a
    # LinkedIn post.
    origin = models.CharField(
        max_length=16, null=True, blank=True, help_text="The research that found it: weekly, daily, or owner."
    )
    suggested_formats = models.JSONField(
        null=True, blank=True, help_text="The formats the research suggests: essay, linkedin, tweet."
    )
    formats_reason = models.TextField(null=True, blank=True, help_text="Why the research suggests those formats.")
    formats = models.JSONField(
        null=True, blank=True, help_text="The formats the owner selected. It starts as the suggestion."
    )
    # One pipeline per idea (EXE-328): the board it lives on until it is written. Nullable so the migration can
    # run before the code that writes it. Empty means the rule of ``ideas.default_pipeline``.
    pipeline = models.CharField(
        max_length=16,
        null=True,
        blank=True,
        help_text="The idea's home pipeline: thought, essay, linkedin, or tweet.",
    )
    # The idea's shared research and argument on the Mac (EXE-282 phase 6): one topic folder that every
    # format of the idea is written from. The Mac reports its path and the argument gate's result. All
    # empty until a Mac that writes from the shared file reports, and nullable so the migration can run
    # before the code that writes them.
    topic_folder = models.CharField(
        max_length=1024, null=True, blank=True, help_text="The idea's topic folder on the Mac, as the Mac reported it."
    )
    argument_status = models.CharField(
        max_length=16,
        null=True,
        blank=True,
        help_text="The argument gate as the Mac last reported it: running, passed, failed, or missing.",
    )
    argument_reason = models.TextField(null=True, blank=True, help_text="Why the argument gate failed, in plain words.")
    argument_at = models.DateTimeField(null=True, blank=True, help_text="When the Mac last reported the argument.")
    # The daily clearing (EXE-330). Nullable so the migration can run before the code that writes them.
    ideas_since = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the owner last moved the card into Ideas. Empty means when it reached the board.",
    )
    cleared_at = models.DateTimeField(
        null=True,
        blank=True,
        db_index=True,
        help_text="When the daily clearing took the card off its board. Empty for a card on the board.",
    )
    cleared_from = models.CharField(
        max_length=16, null=True, blank=True, help_text="The column the card was cleared from: Ideas or Discarded."
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "review_idea"
        constraints = [
            models.UniqueConstraint(fields=["workspace", "source_id"], name="uniq_review_idea_ws_source"),
        ]

    def __str__(self):
        return f"ReviewIdea({self.batch} #{self.number}): {self.source_id}"


class IdeaClearing(models.Model):
    """One day's clearing of a workspace's Ideas boards (EXE-330).

    Once a New York day, the hub clears every card in **Discarded** and every card that has been in **Ideas** for more
    than five days. This row makes the clearing run once a day, and lists each card it cleared with the column it was
    in, so ``ideas.restore_cleared`` can put them back.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey("workspaces.Workspace", on_delete=models.CASCADE, related_name="idea_clearings")
    day = models.DateField(help_text="The New York day of the clearing.")
    cleared = models.JSONField(
        default=list, blank=True, help_text="Each cleared card: its idea id, title, pipeline, column, and origin."
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "review_idea_clearing"
        ordering = ["-day"]
        constraints = [
            models.UniqueConstraint(fields=["workspace", "day"], name="uniq_idea_clearing_ws_day"),
        ]

    def __str__(self):
        return f"IdeaClearing({self.day}: {len(self.cleared or [])} cleared)"


class Tweet(models.Model):
    """One tweet for the owner's X account, written on the Mac and reviewed on the Tweets page.

    The owner reads it beside its background, edits it, and approves or discards
    it. The worker on the owner's Mac claims an approved tweet and posts it
    through the owner's own browser, then reports the outcome. The hub posts
    nothing to X itself.
    """

    class Status(models.TextChoices):
        REVIEW = "review", "To review"
        APPROVED = "approved", "Approved"
        POSTING = "posting", "Posting"
        SCHEDULED = "scheduled", "Scheduled"
        POSTED = "posted", "Posted"
        FAILED = "failed", "Not posted"
        DISCARDED = "discarded", "Discarded"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey("workspaces.Workspace", on_delete=models.CASCADE, related_name="tweets")
    source_id = models.CharField(max_length=255)
    batch = models.CharField(
        max_length=64, blank=True, default="", help_text="The research run, such as 2026-12-03-am."
    )
    number = models.PositiveIntegerField(default=0, help_text="Its place in the batch, from 1.")
    text = models.TextField(help_text="The tweet as it posts. The owner can edit it.")
    written_text = models.TextField(blank=True, default="", help_text="The tweet as the agent last wrote it.")
    context = models.JSONField(
        default=dict, blank=True, help_text="The story, the fact and its source, and the checks."
    )
    max_chars = models.PositiveIntegerField(default=280)
    # The chart or document excerpt the Mac drew for the tweet, as a PNG. The owner can leave it out.
    image = models.BinaryField(null=True, blank=True, editable=False)
    image_on = models.BooleanField(default=True, help_text="False when the owner posts the tweet with no picture.")
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.REVIEW)
    # What the owner asked the agent to change. Not empty while the Mac has a rewrite to make.
    change_request = models.TextField(blank=True, default="")
    change_note = models.TextField(blank=True, default="", help_text="Why the last rewrite wasn't made.")
    claim_token = models.UUIDField(null=True, blank=True)
    claim_expires_at = models.DateTimeField(null=True, blank=True)
    failure_reason = models.TextField(blank=True, default="")
    posted_at = models.DateTimeField(null=True, blank=True)
    posted_url = models.CharField(max_length=1024, blank=True, default="")
    # The time the owner picked with Schedule. Empty when the tweet posts as soon as it's approved.
    scheduled_at = models.DateTimeField(null=True, blank=True)
    # When the last try to post it failed. The Scheduled page's failure alert reads it.
    failed_at = models.DateTimeField(null=True, blank=True)
    platform_post = models.ForeignKey(
        "composer.PlatformPost",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        help_text="The hub post that publishes this tweet through the X API. Empty when the Mac posts it.",
    )
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="tweets_decided"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "review_tweet"
        ordering = ["-created_at", "number"]
        constraints = [models.UniqueConstraint(fields=["workspace", "source_id"], name="uniq_tweet_ws_source")]
        indexes = [models.Index(fields=["workspace", "status", "created_at"], name="idx_tweet_ws_status")]

    def __str__(self):
        return f"Tweet({self.status})"


class Reply(models.Model):
    """One funny reply to a larger account's post on X, written on the Mac and posted by the owner by hand (EXE-332).

    The owner reads the post, its context, and the reply, then copies the reply and posts it on X himself.
    Nothing in the hub posts, likes, follows, or quotes through the X API. A reply has no link to the publish
    engine, to a hub post, or to the Mac's posting job, so no posting path can pick it up.
    """

    class Status(models.TextChoices):
        REVIEW = "review", "To review"
        POSTED = "posted", "Posted"
        SKIPPED = "skipped", "Skipped"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey("workspaces.Workspace", on_delete=models.CASCADE, related_name="replies")
    source_id = models.CharField(max_length=255)
    batch = models.CharField(max_length=64, blank=True, default="", help_text="The run, such as 2026-12-17-0915.")
    number = models.PositiveIntegerField(default=0)
    # The post being answered, as the Mac read it from X.
    post_id = models.CharField(max_length=32, help_text="The X post's numeric ID.")
    author_handle = models.CharField(max_length=32)
    author_name = models.CharField(max_length=255, blank=True, default="")
    post_text = models.TextField(help_text="The whole post, as X returned it.")
    quoted_text = models.TextField(blank=True, default="", help_text="The post it quotes, when X returned it.")
    post_created_at = models.DateTimeField(null=True, blank=True)
    metrics = models.JSONField(default=dict, blank=True, help_text="Likes, replies, and views when the Mac read it.")
    # The reply, the owner's edits, and the other takes he can swap in.
    text = models.TextField(help_text="The reply as it reads in the box. The owner can edit it.")
    written_text = models.TextField(blank=True, default="", help_text="The reply as the agent last wrote it.")
    alternatives = models.JSONField(default=list, blank=True, help_text="Up to two other takes.")
    context = models.JSONField(default=dict, blank=True, help_text="about, why_funny, and facts with their sources.")
    max_chars = models.PositiveIntegerField(default=280)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.REVIEW)
    change_request = models.TextField(blank=True, default="")
    change_note = models.TextField(blank=True, default="", help_text="Why the last rewrite wasn't made.")
    claim_token = models.UUIDField(null=True, blank=True)
    claim_expires_at = models.DateTimeField(null=True, blank=True)
    posted_at = models.DateTimeField(null=True, blank=True)
    skipped_at = models.DateTimeField(null=True, blank=True)
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="replies_decided"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "review_reply"
        ordering = ["-created_at", "number"]
        constraints = [
            models.UniqueConstraint(fields=["workspace", "source_id"], name="uniq_reply_ws_source"),
            models.UniqueConstraint(fields=["workspace", "post_id"], name="uniq_reply_ws_post"),
        ]
        indexes = [models.Index(fields=["workspace", "status", "created_at"], name="idx_reply_ws_status")]

    def __str__(self):
        return f"Reply({self.status})"

    @property
    def post_url(self) -> str:
        """The exact link to the post being answered."""
        return f"https://x.com/{self.author_handle}/status/{self.post_id}"


class XReadUsage(models.Model):
    """How many X post reads the hub has paid for in one New York day (EXE-332).

    The reply reader adds its worst case here before every X call, then corrects it to the count X returned.
    A user read counts as two post reads, because it costs twice as much.
    """

    workspace = models.ForeignKey("workspaces.Workspace", on_delete=models.CASCADE, related_name="x_read_usage")
    day = models.DateField(help_text="The New York day.")
    units = models.PositiveIntegerField(default=0, help_text="Post reads counted, including those reserved.")
    calls = models.PositiveIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "review_x_read_usage"
        constraints = [models.UniqueConstraint(fields=["workspace", "day"], name="uniq_xread_ws_day")]

    def __str__(self):
        return f"XReadUsage({self.day}: {self.units})"


class XUserId(models.Model):
    """The X account id of a handle the reply reader watches (EXE-332).

    A search returns each post's ``author_id`` at no cost. This table turns that id into a handle. The hub fills a
    row once, by one ``users/by`` lookup, and never looks the handle up again.
    """

    workspace = models.ForeignKey("workspaces.Workspace", on_delete=models.CASCADE, related_name="x_user_ids")
    handle = models.CharField(max_length=15, help_text="Lower case.")
    user_id = models.CharField(max_length=20)
    username = models.CharField(max_length=15, help_text="As X writes it.")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "review_x_user_id"
        constraints = [models.UniqueConstraint(fields=["workspace", "handle"], name="uniq_xuser_ws_handle")]

    def __str__(self):
        return f"XUserId({self.handle}: {self.user_id})"


class IdeaOutput(models.Model):
    """One format written from one idea: a LinkedIn post, a tweet, or (from phase 7) an essay (EXE-282).

    Moving a card to **Write these** makes one of these for each format the
    owner selected, and queues its writing job. A LinkedIn output is written
    through a ``WorkspaceChatRequest`` that names the idea, as before; its post
    also fills ``composer.Idea.post``. A tweet output is a job of its own that
    the Mac claims through ``POST /api/v1/review/jobs/claim`` with the kind
    ``write``. The card's column follows its outputs.
    """

    class Format(models.TextChoices):
        ESSAY = "essay", "Essay"
        LINKEDIN = "linkedin", "LinkedIn post"
        TWEET = "tweet", "Tweet"
        # EXE-329. The script a Founder Thought produces for a short video. Written only for that pipeline.
        SCRIPT = "script", "Video script"

    class Status(models.TextChoices):
        QUEUED = "queued", "Queued"
        WRITING = "writing", "Writing"
        WRITTEN = "written", "Written"
        FAILED = "failed", "Not written"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey("workspaces.Workspace", on_delete=models.CASCADE, related_name="idea_outputs")
    idea = models.ForeignKey("composer.Idea", on_delete=models.CASCADE, related_name="outputs")
    format = models.CharField(max_length=16, choices=Format.choices)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.QUEUED)
    post = models.ForeignKey(
        "composer.Post", on_delete=models.SET_NULL, null=True, blank=True, related_name="idea_outputs"
    )
    tweet = models.OneToOneField(Tweet, on_delete=models.SET_NULL, null=True, blank=True, related_name="idea_output")
    # The chat request that writes a LinkedIn output.
    request = models.ForeignKey(
        WorkspaceChatRequest, on_delete=models.SET_NULL, null=True, blank=True, related_name="idea_outputs"
    )
    claim_token = models.UUIDField(null=True, blank=True)
    claimed_at = models.DateTimeField(null=True, blank=True)
    claim_expires_at = models.DateTimeField(null=True, blank=True)
    claim_count = models.PositiveIntegerField(default=0)
    failure_reason = models.TextField(blank=True, default="")
    # EXE-282 phase 6. True when this format is written from the idea's shared research and argument:
    # a pick of more than one format, or "Also write as". Empty for a pick of one format.
    uses_argument = models.BooleanField(
        null=True, blank=True, help_text="Written from the idea's shared research and argument."
    )
    # What the Mac wrote it from: "argument" (the shared argument.json) or "research" (the idea's research record).
    written_from = models.CharField(max_length=16, null=True, blank=True)
    # The step that failed: "argument" when the argument gate failed for every format of the idea.
    failed_step = models.CharField(max_length=16, null=True, blank=True)
    # EXE-282 phase 7. An essay output can't be claimed before this time: 6:00 a.m. New York time on a Monday
    # (``posting_days.essay_write_release``). Empty for every other format, and for an essay released early.
    not_before = models.DateTimeField(null=True, blank=True)
    essay = models.OneToOneField(
        "review.Essay", on_delete=models.SET_NULL, null=True, blank=True, related_name="idea_output"
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    completed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "review_idea_output"
        ordering = ["created_at"]
        constraints = [models.UniqueConstraint(fields=["idea", "format"], name="uniq_idea_output_format")]
        indexes = [models.Index(fields=["workspace", "status", "created_at"], name="idx_idea_output_ws_status")]

    def __str__(self):
        return f"IdeaOutput({self.format}, {self.status})"


# Where the essay's address goes in the LinkedIn post and the tweet that introduce an essay (EXE-282 phase 7). The
# hub puts the Substack address in its place when the owner saves it. A tweet counts it as a link: 23 characters.
ESSAY_LINK_PLACEHOLDER = "[ESSAY LINK]"


class Essay(models.Model):
    """One long-form essay for Substack and Medium, written from one idea, reviewed on the Essays page (EXE-282 phase 7).

    The Mac writes it on a Monday from the idea's shared research and argument: GPT writes every word, and the
    checks run on the Mac. It arrives with its cartoon, which the LinkedIn post that introduces it shares, and with
    that post and a tweet. Both hold ``essays.PLACEHOLDER`` where the essay's address goes, and neither can post
    until the owner saves the essay's Substack address. The essay's default time is the next open Wednesday at
    8:00 a.m. New York time. At its time it is "Ready to publish": the owner pastes it into Substack (phase 8 posts
    it from Chrome) and saves its address, which publishes the introduction pieces at their times.
    """

    class Status(models.TextChoices):
        REVIEW = "review", "Ready for review"
        SCHEDULED = "scheduled", "Scheduled"
        PUBLISHED = "published", "Published"
        DISCARDED = "discarded", "Discarded"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey("workspaces.Workspace", on_delete=models.CASCADE, related_name="essays")
    idea = models.ForeignKey("composer.Idea", on_delete=models.SET_NULL, null=True, blank=True, related_name="essays")
    source_id = models.CharField(max_length=255)
    title = models.CharField(max_length=300)
    subtitle = models.CharField(max_length=300, blank=True, default="")
    body = models.TextField(help_text="Markdown.")
    # The essay as GPT last wrote it. A direct edit changes title, subtitle, and body only.
    written_title = models.CharField(max_length=300, blank=True, default="")
    written_subtitle = models.CharField(max_length=300, blank=True, default="")
    written_body = models.TextField(blank=True, default="")
    context = models.JSONField(
        default=dict, blank=True, help_text="The argument, the sources, the topic folder, and the checks the Mac ran."
    )
    cartoon = models.ForeignKey(
        "media_library.MediaAsset", on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    cartoon_alt = models.TextField(blank=True, default="")
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.REVIEW)
    # A change the owner asked GPT to make. Not empty while the Mac has the change to make.
    change_request = models.TextField(blank=True, default="")
    change_note = models.TextField(blank=True, default="", help_text="Why the last change wasn't made.")
    change_reply = models.TextField(blank=True, default="", help_text="What GPT changed last time, in its words.")
    claim_token = models.UUIDField(null=True, blank=True)
    claim_expires_at = models.DateTimeField(null=True, blank=True)
    claim_count = models.PositiveIntegerField(default=0)
    scheduled_at = models.DateTimeField(null=True, blank=True)
    # True when the owner picked the time; False when it took the default Wednesday.
    time_picked = models.BooleanField(default=False)
    published_at = models.DateTimeField(null=True, blank=True)
    substack_url = models.CharField(max_length=1024, blank=True, default="")
    medium_url = models.CharField(max_length=1024, blank=True, default="")
    intro_post = models.ForeignKey(
        "composer.Post", on_delete=models.SET_NULL, null=True, blank=True, related_name="introduced_essays"
    )
    intro_tweet = models.ForeignKey(
        Tweet, on_delete=models.SET_NULL, null=True, blank=True, related_name="introduced_essays"
    )
    # Times the owner picked for the introduction pieces before the essay had its address. Empty means the default.
    intro_post_at = models.DateTimeField(null=True, blank=True)
    intro_tweet_at = models.DateTimeField(null=True, blank=True)
    # When the owner pressed Schedule on each introduction piece before the essay had its address, and who did.
    # Empty means not scheduled: the piece posts nothing, even after the address arrives.
    intro_post_scheduled_at = models.DateTimeField(null=True, blank=True)
    intro_post_scheduled_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    intro_tweet_scheduled_at = models.DateTimeField(null=True, blank=True)
    intro_tweet_scheduled_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    # The introduction pieces the Mac couldn't write, each with its plain reason: {"tweet": "...", "post": "..."}.
    # Empty means both were written. The essay is written all the same (EXE-282, 8 December 2026).
    missing_pieces = models.JSONField(null=True, blank=True)
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    # Phase 8: the Mac schedules the essay on Substack through the owner's Chrome and imports it into Medium an
    # hour later (``essay_publishing``). Every column is nullable, so the migration can run before the code.
    # The Substack draft's edit address, once the Mac made the draft.
    substack_draft_url = models.CharField(max_length=1024, null=True, blank=True)
    # The time Substack holds the essay for, as the Mac read it back from Substack. Empty: not scheduled there.
    substack_scheduled_at = models.DateTimeField(null=True, blank=True)
    # "Also publish on Medium". Empty means on, the default; False means the owner turned it off.
    medium_enabled = models.BooleanField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    @property
    def medium_on(self) -> bool:
        return self.medium_enabled is not False

    class Meta:
        db_table = "review_essay"
        ordering = ["-created_at"]
        constraints = [models.UniqueConstraint(fields=["workspace", "source_id"], name="uniq_essay_ws_source")]
        indexes = [models.Index(fields=["workspace", "status", "created_at"], name="idx_essay_ws_status")]

    def __str__(self):
        return f"Essay({self.status}): {self.title[:40]}"


class ThoughtScript(models.Model):
    """The script of a short video, written from a Founder Thought and filmed by the owner (EXE-329).

    The Mac writes the words he reads, with an optional list of on-screen text notes. He edits the words in
    place, asks for changes, reads them from the teleprompter, films them, and uploads the recording. The upload
    queues an edit job for the Mac, which sends back the finished vertical video through the hub's video
    submission (``POST /api/v1/review/items``): that is a ``composer.Post``, ``video_post``, that he reviews and
    schedules to TikTok, YouTube Shorts, and Instagram like any other video. The tweet and the post of the same
    Founder Thought never wait for the video.
    """

    class Status(models.TextChoices):
        REVIEW = "review", "Ready to film"
        DISCARDED = "discarded", "Discarded"

    class Edit(models.TextChoices):
        NONE = "none", "No recording"
        QUEUED = "queued", "Edit queued"
        EDITING = "editing", "Editing"
        DONE = "done", "Ready to review"
        FAILED = "failed", "Not edited"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey("workspaces.Workspace", on_delete=models.CASCADE, related_name="thought_scripts")
    idea = models.ForeignKey("composer.Idea", on_delete=models.SET_NULL, null=True, blank=True, related_name="scripts")
    source_id = models.CharField(max_length=255)
    title = models.CharField(max_length=300)
    hook = models.TextField(blank=True, default="", help_text="The opening line or two.")
    body = models.TextField(help_text="The words he reads. The owner can edit it.")
    written_body = models.TextField(blank=True, default="", help_text="The words as GPT last wrote them.")
    on_screen = models.JSONField(default=list, blank=True, help_text="Optional notes for text on screen.")
    estimated_seconds = models.PositiveIntegerField(
        null=True, blank=True, help_text="The Mac's estimate, if it sent one."
    )
    sources = models.JSONField(default=list, blank=True, help_text="A list of {label, url}.")
    context = models.JSONField(default=dict, blank=True, help_text="The story, the take, and the checks the Mac ran.")
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.REVIEW)
    # A change the owner asked GPT to make. Not empty while the Mac has the change to make.
    change_request = models.TextField(blank=True, default="")
    change_note = models.TextField(blank=True, default="", help_text="Why the last change wasn't made.")
    change_reply = models.TextField(blank=True, default="", help_text="What GPT changed last time, in its words.")
    claim_token = models.UUIDField(null=True, blank=True)
    claim_expires_at = models.DateTimeField(null=True, blank=True)
    claim_count = models.PositiveIntegerField(default=0)
    # The recording and its edit.
    recording = models.ForeignKey(
        "media_library.MediaAsset", on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    recorded_at = models.DateTimeField(null=True, blank=True)
    edit_status = models.CharField(max_length=10, choices=Edit.choices, default=Edit.NONE)
    edit_reason = models.TextField(blank=True, default="", help_text="Why the last edit wasn't made.")
    edit_claim_token = models.UUIDField(null=True, blank=True)
    edit_claim_expires_at = models.DateTimeField(null=True, blank=True)
    edit_claim_count = models.PositiveIntegerField(default=0)
    video_post = models.ForeignKey(
        "composer.Post", on_delete=models.SET_NULL, null=True, blank=True, related_name="thought_scripts"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "review_thought_script"
        ordering = ["-created_at"]
        constraints = [models.UniqueConstraint(fields=["workspace", "source_id"], name="uniq_thought_script_source")]
        indexes = [models.Index(fields=["workspace", "edit_status"], name="idx_thought_script_edit")]

    def __str__(self):
        return f"ThoughtScript({self.status}): {self.title[:40]}"


class FounderQuestion(models.Model):
    """One card on the Questions page of Founder Thoughts: a founder prompt, or a question made from a call (EXE-331).

    The 40 prompts (``founder_prompts.PROMPTS``) stay in rotation: ``seen`` marks the ones already shown in this
    cycle. A question from a call closes when the owner skips or answers it, or when it expires. One question at a
    time is on the page (``showing``), so a reload keeps the same question and its saved draft.
    """

    class Kind(models.TextChoices):
        PROMPT = "prompt", "Founder prompt"
        CALL = "call", "From your calls"

    class Closed(models.TextChoices):
        SKIPPED = "skipped", "Skipped"
        ANSWERED = "answered", "Answered"
        EXPIRED = "expired", "Expired"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey("workspaces.Workspace", on_delete=models.CASCADE, related_name="founder_questions")
    kind = models.CharField(max_length=8, choices=Kind.choices)
    key = models.CharField(max_length=255, help_text="Stable name of the card, so a repeat submit adds none.")
    name = models.CharField(max_length=80, blank=True, default="", help_text="The prompt's type, such as Origin story.")
    text = models.TextField()
    source = models.CharField(max_length=255, blank=True, default="", help_text="Where a call question came from.")
    call_date = models.DateField(null=True, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    draft = models.TextField(blank=True, default="", help_text="What the owner typed so far, saved as he types.")
    seen = models.BooleanField(default=False, help_text="A prompt already shown in this cycle.")
    showing = models.BooleanField(default=False)
    closed_as = models.CharField(max_length=10, choices=Closed.choices, blank=True, default="")
    closed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "review_founder_question"
        ordering = ["created_at"]
        constraints = [
            models.UniqueConstraint(fields=["workspace", "key"], name="uniq_founder_question_key"),
            models.UniqueConstraint(
                fields=["workspace"], condition=models.Q(showing=True), name="uniq_founder_question_showing"
            ),
        ]

    def __str__(self):
        return f"FounderQuestion({self.kind}): {self.text[:40]}"


class FounderAnswer(models.Model):
    """What the owner typed for one question, in his exact words, with where the question came from (EXE-331).

    The Mac claims it, picks the format the answer suits, and the hub then makes an idea from it and queues that
    format's writing (``founder_cards.placed``). The words stay here unchanged, whatever happens to the idea.
    """

    class Status(models.TextChoices):
        QUEUED = "queued", "Queued"
        PLACING = "placing", "Choosing the format"
        PLACED = "placed", "Sent to be written"
        FAILED = "failed", "Not written"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey("workspaces.Workspace", on_delete=models.CASCADE, related_name="founder_answers")
    question = models.ForeignKey(
        FounderQuestion, on_delete=models.SET_NULL, null=True, blank=True, related_name="answers"
    )
    question_kind = models.CharField(max_length=8, choices=FounderQuestion.Kind.choices)
    question_name = models.CharField(max_length=80, blank=True, default="")
    question_text = models.TextField()
    source = models.CharField(max_length=255, blank=True, default="")
    call_date = models.DateField(null=True, blank=True)
    words = models.TextField(help_text="His exact words.")
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.QUEUED)
    failure_reason = models.TextField(blank=True, default="")
    claim_token = models.UUIDField(null=True, blank=True)
    claim_expires_at = models.DateTimeField(null=True, blank=True)
    claim_count = models.PositiveIntegerField(default=0)
    idea = models.ForeignKey(
        "composer.Idea", on_delete=models.SET_NULL, null=True, blank=True, related_name="founder_answers"
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "review_founder_answer"
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["workspace", "status"], name="idx_founder_answer_status")]

    def __str__(self):
        return f"FounderAnswer({self.status}): {self.words[:40]}"


class EssayPublishJob(models.Model):
    """One browser job the Mac runs for an essay through the owner's signed-in Chrome (EXE-282 phase 8).

    ``substack-schedule`` makes the Substack draft and sets Substack's own scheduler to the essay's time.
    ``substack-update`` makes the draft match the hub after Change time, Unschedule, or a text edit.
    ``substack-verify`` opens the public page after the essay's time and reports its address.
    ``medium-import`` imports the published essay into Medium an hour later and publishes the story.
    The Mac claims each one through the one claim call, as the kind ``publish``.
    """

    class Kind(models.TextChoices):
        SUBSTACK_SCHEDULE = "substack-schedule", "Schedule on Substack"
        SUBSTACK_UPDATE = "substack-update", "Update Substack"
        SUBSTACK_VERIFY = "substack-verify", "Check the Substack page"
        MEDIUM_IMPORT = "medium-import", "Import into Medium"

    class Status(models.TextChoices):
        QUEUED = "queued", "Queued"
        CLAIMED = "claimed", "Claimed"
        DONE = "done", "Done"
        FAILED = "failed", "Failed"
        CANCELED = "canceled", "Canceled"

    OPEN_STATUSES = (Status.QUEUED, Status.CLAIMED)

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey("workspaces.Workspace", on_delete=models.CASCADE, related_name="essay_publish_jobs")
    essay = models.ForeignKey(Essay, on_delete=models.CASCADE, related_name="publish_jobs")
    kind = models.CharField(max_length=24, choices=Kind.choices)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.QUEUED)
    # For an update: what changed on the hub ("time", "unschedule", "text"). The Mac makes the whole draft match.
    changes = models.JSONField(default=list, blank=True)
    # The job waits until this time: the essay's time plus a few minutes to check the page, or the next morning.
    not_before = models.DateTimeField(null=True, blank=True)
    # The checks a verify job has made.
    attempt = models.PositiveIntegerField(default=0)
    # What the hub asked for when the Mac claimed it: the essay's time (empty: unscheduled), and the text's
    # fingerprint. A result that no longer matches the essay queues an update.
    target_at = models.DateTimeField(null=True, blank=True)
    target_text = models.CharField(max_length=64, blank=True, default="")
    claim_token = models.UUIDField(null=True, blank=True)
    claim_expires_at = models.DateTimeField(null=True, blank=True)
    claim_count = models.PositiveIntegerField(default=0)
    # Where a failed job stopped, and why, in plain words.
    step = models.CharField(max_length=200, blank=True, default="")
    reason = models.TextField(blank=True, default="")
    # What the Mac reported: the draft's address, the time it read back, the public address, the Medium story.
    result = models.JSONField(default=dict, blank=True)
    alert_dismissed_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    completed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "review_essay_publish_job"
        ordering = ["created_at"]
        indexes = [
            models.Index(fields=["workspace", "status", "not_before"], name="idx_essayjob_ws_status"),
            models.Index(fields=["essay", "kind", "status"], name="idx_essayjob_essay_kind"),
        ]

    def __str__(self):
        return f"EssayPublishJob({self.kind}, {self.status})"


class EssayPieceJob(models.Model):
    """Writing one introduction piece of an essay again on the Mac: the owner's Try again (EXE-282).

    The Mac claims it as the kind ``piece`` and writes only that piece from the essay's folder: it reuses the saved
    essay and cartoon, and never rewrites the essay or redraws the cartoon.
    """

    class Piece(models.TextChoices):
        POST = "post", "LinkedIn post"
        TWEET = "tweet", "Tweet"

    class Status(models.TextChoices):
        QUEUED = "queued", "Queued"
        CLAIMED = "claimed", "Claimed"
        DONE = "done", "Done"
        FAILED = "failed", "Failed"

    OPEN_STATUSES = (Status.QUEUED, Status.CLAIMED)

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey("workspaces.Workspace", on_delete=models.CASCADE, related_name="essay_piece_jobs")
    essay = models.ForeignKey(Essay, on_delete=models.CASCADE, related_name="piece_jobs")
    piece = models.CharField(max_length=8, choices=Piece.choices)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.QUEUED)
    claim_token = models.UUIDField(null=True, blank=True)
    claim_expires_at = models.DateTimeField(null=True, blank=True)
    claim_count = models.PositiveIntegerField(default=0)
    reason = models.TextField(blank=True, default="")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    completed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "review_essay_piece_job"
        ordering = ["created_at"]
        indexes = [models.Index(fields=["workspace", "status"], name="idx_essaypiece_ws_status")]

    def __str__(self):
        return f"EssayPieceJob({self.piece}, {self.status})"


class EssayArgument(models.Model):
    """The argument an essay is written from, which the owner approves first (EXE-282, 8 December 2026).

    Picking an idea with Essay ticked queues its essay output and this argument. GPT drafts it on the Mac from the
    idea's research: the claim, the opening story, the points in order with the evidence for each and its source,
    the strongest counterargument and the answer to it, and the ending. The owner edits the text in place or asks GPT
    for changes in its chat. Nothing is written until he presses "Approve argument": then the essay output can be
    claimed, and GPT writes the essay with this text as its only brief. Approving it schedules nothing.
    """

    class Status(models.TextChoices):
        DRAFTING = "drafting", "Argument being drafted"
        READY = "ready", "Argument ready"
        CHANGING = "changing", "Being revised"
        APPROVED = "approved", "Argument approved"
        FAILED = "failed", "Argument not drafted"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey("workspaces.Workspace", on_delete=models.CASCADE, related_name="essay_arguments")
    output = models.OneToOneField(IdeaOutput, on_delete=models.CASCADE, related_name="essay_argument")
    idea = models.ForeignKey("composer.Idea", on_delete=models.CASCADE, related_name="essay_arguments")
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.DRAFTING)
    text = models.TextField(blank=True, default="", help_text="The argument as it stands, in Markdown.")
    drafted_text = models.TextField(blank=True, default="", help_text="The argument as GPT last wrote it.")
    structured = models.JSONField(null=True, blank=True, help_text="GPT's last argument as fields.")
    context = models.JSONField(default=dict, blank=True, help_text="The sources and the checks the Mac ran.")
    # A change the owner asked GPT to make. Not empty while the Mac has the change to make.
    change_request = models.TextField(blank=True, default="")
    change_note = models.TextField(blank=True, default="", help_text="Why the last change wasn't made.")
    change_reply = models.TextField(blank=True, default="", help_text="What GPT changed last time, in its words.")
    failure_reason = models.TextField(blank=True, default="", help_text="Why the draft wasn't made.")
    claim_token = models.UUIDField(null=True, blank=True)
    claim_expires_at = models.DateTimeField(null=True, blank=True)
    claim_count = models.PositiveIntegerField(default=0)
    approved_at = models.DateTimeField(null=True, blank=True)
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "review_essay_argument"
        ordering = ["created_at"]
        indexes = [models.Index(fields=["workspace", "status"], name="idx_essayarg_ws_status")]

    def __str__(self):
        return f"EssayArgument({self.status})"


class EssayArgumentVersion(models.Model):
    """One version of an essay's argument: GPT's draft, a direct edit, a GPT revision, or a restore of an earlier
    version. Any version can be restored as the present text."""

    class Source(models.TextChoices):
        DRAFT = "draft", "Drafted by GPT"
        EDIT = "edit", "Edited by you"
        REVISION = "revision", "Revised by GPT"
        RESTORE = "restore", "Restored"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    argument = models.ForeignKey(EssayArgument, on_delete=models.CASCADE, related_name="versions")
    number = models.PositiveIntegerField()
    source = models.CharField(max_length=10, choices=Source.choices)
    text = models.TextField()
    # GPT's reply for a revision, or the change the owner asked for.
    note = models.TextField(blank=True, default="")
    # The hub's checks on a direct edit, each in plain words. Empty when they pass or for GPT's versions.
    warnings = models.JSONField(default=list, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "review_essay_argument_version"
        ordering = ["number"]
        constraints = [models.UniqueConstraint(fields=["argument", "number"], name="uniq_essayarg_version")]

    def __str__(self):
        return f"EssayArgumentVersion({self.number}, {self.source})"


class EssayPublishSetup(models.Model):
    """What the Mac reports about its essay publishing settings in each claim call (EXE-282 phase 8).

    The Substack publication's address and the Medium account live in a file on the Mac, with no credentials: the
    browser steps use the owner's signed-in Chrome. An empty ``substack_url`` means the file isn't filled in, and
    essays keep the manual handoff.
    """

    workspace = models.OneToOneField(
        "workspaces.Workspace", on_delete=models.CASCADE, related_name="essay_publish_setup", primary_key=True
    )
    substack_url = models.CharField(max_length=1024, blank=True, default="")
    medium_account = models.CharField(max_length=200, blank=True, default="")
    config_file = models.CharField(max_length=1024, blank=True, default="")
    reported_at = models.DateTimeField()

    class Meta:
        db_table = "review_essay_publish_setup"


class EditCheck(models.Model):
    """The checks on one text the owner edited in place: a LinkedIn post's text or a tweet (EXE-282).

    The hub can't run the checks, because they read the post's research on the
    owner's Mac. Saving a direct edit queues one of these for that exact text.
    The Mac review worker claims it, runs the checks that need no model, and
    reports the warnings. The page shows a result only while the text it checked
    is the text that publishes. A warning never blocks approval.
    """

    class Status(models.TextChoices):
        QUEUED = "queued", "Queued"
        CLAIMED = "claimed", "Claimed"
        DONE = "done", "Done"
        FAILED = "failed", "Failed"
        SKIPPED = "skipped", "Replaced by a later edit"

    OPEN_STATUSES = (Status.QUEUED, Status.CLAIMED)

    class Target(models.TextChoices):
        LINKEDIN = "linkedin", "LinkedIn post"
        TWEET = "tweet", "Tweet"
        # EXE-282 phase 7. The hub runs an essay's checks itself when the edit is saved: they need no model and
        # read only the essay and the argument the Mac sent with it.
        ESSAY = "essay", "Essay"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey("workspaces.Workspace", on_delete=models.CASCADE, related_name="edit_checks")
    target = models.CharField(max_length=16, choices=Target.choices)
    essay = models.ForeignKey(
        "review.Essay", on_delete=models.CASCADE, null=True, blank=True, related_name="edit_checks"
    )
    post = models.ForeignKey(
        "composer.Post", on_delete=models.CASCADE, null=True, blank=True, related_name="edit_checks"
    )
    version = models.ForeignKey(
        "composer.PostVersion",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="edit_checks",
        help_text="The version the owner's edit saved.",
    )
    tweet = models.ForeignKey(Tweet, on_delete=models.CASCADE, null=True, blank=True, related_name="edit_checks")
    text = models.TextField(help_text="The exact text the checks ran on.")
    max_chars = models.PositiveIntegerField(null=True, blank=True, help_text="A tweet's character limit.")
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.QUEUED)
    claim_token = models.UUIDField(null=True, blank=True)
    claimed_at = models.DateTimeField(null=True, blank=True)
    claim_expires_at = models.DateTimeField(null=True, blank=True)
    claim_count = models.PositiveIntegerField(default=0)
    warnings = models.JSONField(default=list, blank=True, help_text="Each warning in plain words.")
    sources_available = models.BooleanField(
        null=True, blank=True, help_text="False when the post's run folder isn't on the Mac, so only the length ran."
    )
    failure_reason = models.TextField(blank=True, default="")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="edit_checks"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "review_edit_check"
        ordering = ["created_at"]
        indexes = [models.Index(fields=["workspace", "status", "created_at"], name="idx_edit_check_ws_status")]

    def __str__(self):
        return f"EditCheck({self.target}, {self.status})"


class DismissedFailure(models.Model):
    """The owner dismissed the failure alert for one post or tweet on the Scheduled page.

    A dismissal covers the failures up to ``dismissed_at``. When the same post
    fails again later, its line comes back.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey("workspaces.Workspace", on_delete=models.CASCADE, related_name="+")
    platform_post = models.ForeignKey(
        "composer.PlatformPost", on_delete=models.CASCADE, null=True, blank=True, related_name="+"
    )
    tweet = models.ForeignKey(Tweet, on_delete=models.CASCADE, null=True, blank=True, related_name="+")
    dismissed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    dismissed_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "review_dismissed_failure"
        indexes = [models.Index(fields=["workspace", "dismissed_at"], name="idx_dismissed_fail_ws")]


class ShowCard(models.Model):
    """One video for the show on the Show board: a guest interview or a solo scripted video.

    The Mac submits a card with a stable ``key``, so a repeat submit makes no
    second card. The owner drags the card through the stages. ``details`` holds
    the research: a structured record (a guest's role, audience, and sources) or
    plain text. ``draft`` holds the outreach email draft for a guest or the
    script for a solo video. ``links`` holds ``{label, url}`` pairs, such as the
    booking link, the recording, the release form, and the episode.
    """

    class Kind(models.TextChoices):
        GUEST = "guest", "Guest"
        SOLO = "solo", "Solo"

    class Stage(models.TextChoices):
        IDEAS = "ideas", "Ideas"
        REACH_OUT = "reach_out", "Reach out"
        IN_CONVERSATION = "in_conversation", "In conversation"
        BOOKED = "booked", "Booked"
        RECORDED = "recorded", "Recorded"
        EDITING = "editing", "Editing"
        REVIEW = "review", "Review"
        PUBLISHED = "published", "Published"
        DISCARDED = "discarded", "Discarded"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey("workspaces.Workspace", on_delete=models.CASCADE, related_name="show_cards")
    key = models.CharField(max_length=200, help_text="Stable name from the Mac, such as guest:helen-toner.")
    kind = models.CharField(max_length=8, choices=Kind.choices)
    title = models.CharField(max_length=300)
    summary = models.TextField(blank=True, default="", help_text="One or two lines shown on the card.")
    details = models.JSONField(default=dict, blank=True, help_text="A structured record, or plain text.")
    stage = models.CharField(max_length=20, choices=Stage.choices, default=Stage.IDEAS)
    position = models.IntegerField(default=0, help_text="Order in the column: the lowest number is at the top.")
    links = models.JSONField(default=list, blank=True, help_text="A list of {label, url}.")
    draft = models.TextField(blank=True, default="", help_text="The outreach email draft, or the solo script.")
    note = models.TextField(blank=True, default="", help_text="A status line, or why a job failed.")
    title_plan = models.JSONField(
        default=dict,
        blank=True,
        help_text="Topic evidence and drafted title options: {evidence, titles, thumbnail_texts}. The Mac writes it.",
    )
    picked_title = models.CharField(
        max_length=300,
        blank=True,
        default="",
        help_text="The title the owner picked from the title options. Only the owner sets it.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "review_show_card"
        ordering = ["position", "created_at"]
        constraints = [models.UniqueConstraint(fields=["workspace", "key"], name="uniq_show_card_key")]
        indexes = [models.Index(fields=["workspace", "stage", "position"], name="idx_show_card_ws_stage")]

    def __str__(self):
        return f"ShowCard({self.key}, {self.stage})"


class ShowJob(models.Model):
    """Work the Mac does for one card on the Show board.

    A move to **Reach out** queues ``outreach`` for a guest (write the outreach
    email draft) or ``script`` for a solo video (write the script). A move to
    **Recorded** queues ``produce``. For a guest, a move to **In conversation** queues
    ``followup``, **Booked** queues ``prepare``, and **Published** queues ``share``.
    A card has one open job of a kind at a time.
    """

    class Kind(models.TextChoices):
        OUTREACH = "outreach", "Outreach draft"
        SCRIPT = "script", "Script"
        PRODUCE = "produce", "Production"
        FOLLOWUP = "followup", "Follow-up email"
        PREPARE = "prepare", "Interview preparation"
        SHARE = "share", "Share email"

    class Status(models.TextChoices):
        QUEUED = "queued", "Queued"
        CLAIMED = "claimed", "Claimed"
        DONE = "done", "Done"
        FAILED = "failed", "Failed"
        CANCELLED = "cancelled", "Cancelled"

    OPEN_STATUSES = (Status.QUEUED, Status.CLAIMED)

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey("workspaces.Workspace", on_delete=models.CASCADE, related_name="show_jobs")
    card = models.ForeignKey(ShowCard, on_delete=models.CASCADE, related_name="jobs")
    kind = models.CharField(max_length=10, choices=Kind.choices)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.QUEUED)
    claim_token = models.UUIDField(null=True, blank=True)
    claimed_at = models.DateTimeField(null=True, blank=True)
    claim_expires_at = models.DateTimeField(null=True, blank=True)
    claim_count = models.PositiveIntegerField(default=0)
    note = models.TextField(blank=True, default="", help_text="What the Mac reported when the job ended.")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "review_show_job"
        ordering = ["created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["card", "kind"],
                condition=models.Q(status__in=["queued", "claimed"]),
                name="uniq_show_job_open_kind",
            )
        ]
        indexes = [models.Index(fields=["workspace", "status", "created_at"], name="idx_show_job_ws_status")]

    def __str__(self):
        return f"ShowJob({self.kind}, {self.status})"


class ControlSnapshot(models.Model):
    """One snapshot of the marketing and sales control center, posted by the Mac every five minutes.

    The page shows the newest one. The hub keeps the last 20 for each workspace and deletes older ones. ``payload``
    is the Mac's JSON as sent (``schemaVersion`` 1). ``state_token`` changes with every post, so the page's poll can
    answer 204 until a new snapshot arrives.
    """

    KEEP = 20

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey("workspaces.Workspace", on_delete=models.CASCADE, related_name="control_snapshots")
    payload = models.JSONField()
    as_of = models.DateTimeField(help_text="When the Mac built the snapshot.")
    received_at = models.DateTimeField(default=timezone.now)
    state_token = models.CharField(max_length=64)

    class Meta:
        db_table = "review_control_snapshot"
        ordering = ["-received_at"]
        indexes = [models.Index(fields=["workspace", "-received_at"], name="idx_control_snap_ws_recv")]

    def __str__(self):
        return f"ControlSnapshot({self.as_of:%Y-%m-%d %H:%M})"


class ControlRequest(models.Model):
    """A change the owner made on the Control center page that the Mac must apply (EXE-298, phase 2).

    The hub never edits the Mac's records. It stores the change here, shows the requested value at once marked "Saving
    to your Mac", and waits. The Mac pulls pending requests with ``GET /api/v1/review/control/requests``, applies each
    one, and reports ``applied`` or ``rejected`` (with a plain reason). ``firm_id`` holds the subject of the request. ``kind``
    is one of:

    * ``stall``: the subject is a firm. ``payload`` holds ``reason`` (a key from ``control.STALL_REASONS``),
      ``revisit_date``, and ``next_step``.
    * ``goal_target`` (phase 3): the subject is a goal key. ``payload`` is ``{"changes": [{"measure": id, "min"?, "max"?}]}``.
    * ``test_approve``, ``test_drop``, ``test_keep`` (phase 3): the subject is a test key. ``payload`` is empty, except that a
      drop can hold ``reason`` (one line, up to 200 characters). A drop that still waits can be deleted by the owner's Undo.
    """

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        APPLIED = "applied", "Applied"
        REJECTED = "rejected", "Rejected"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey("workspaces.Workspace", on_delete=models.CASCADE, related_name="control_requests")
    kind = models.CharField(max_length=24, default="stall")
    firm_id = models.CharField(max_length=80)
    payload = models.JSONField(default=dict)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="control_requests"
    )
    created_at = models.DateTimeField(default=timezone.now)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.PENDING)
    applied_at = models.DateTimeField(null=True, blank=True)
    error = models.TextField(blank=True, default="")

    class Meta:
        db_table = "review_control_request"
        ordering = ["created_at"]
        indexes = [
            models.Index(fields=["workspace", "status", "created_at"], name="idx_control_req_ws_status"),
            models.Index(fields=["workspace", "firm_id", "-created_at"], name="idx_control_req_ws_firm"),
        ]

    def __str__(self):
        return f"ControlRequest({self.kind} {self.firm_id} {self.status})"
