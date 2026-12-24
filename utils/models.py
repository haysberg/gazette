import asyncio
import html
import re
from calendar import timegm
from datetime import datetime, timedelta

import feedparser
import httpx
from pydantic import NaiveDatetime
from sqlalchemy import Index
from sqlmodel import Field, Relationship, Session, SQLModel, select

from utils import engine
from utils.logs import logger

FEED_TIMEOUT = 30
FEED_CONNECT_TIMEOUT = 10

# Feeds are fetched through a shared client so a handful of slow origins cannot
# saturate a single-vCPU box. `feedparser.parse` used to do its own blocking
# urllib fetch inside a thread, where a hung origin pinned a thread-pool worker
# forever: `asyncio.wait_for` cancels the await, not the thread.
MAX_CONCURRENT_FETCHES = 10

USER_AGENT = 'Gazette/1.0 (+https://insoumis.news/)'

# A failing feed is retried later and later instead of being dropped for the
# lifetime of the process: 15 min, 30 min, 1 h… capped at 6 h.
RETRY_BASE_SECONDS = 15 * 60
RETRY_MAX_SECONDS = 6 * 60 * 60

# Some feeds expose an <accessPermission> tag and can be filtered directly. For
# the others (Reflets, Arrêt sur Images…) paywalled articles are only marked on
# the article page, so `free_only` feeds get their new articles checked here.
PAYWALL_MAX_CHECKS = 50
PAYWALL_RE = re.compile(
	r'('
	r'r[ée]serv[ée]e?s? aux abonn'
	r'|article r[ée]serv[ée]'
	r'|contenu r[ée]serv[ée]'
	r'|cet article est r[ée]serv[ée]'
	r'|isAccessibleForFree"?\s*:\s*false'
	r'|subscriber-only'
	r'|subscribe to (read|continue)'
	r'|abonn[ée]s? pour lire'
	r')',
	re.I,
)

_fetch_semaphore = asyncio.Semaphore(MAX_CONCURRENT_FETCHES)
_client: httpx.AsyncClient | None = None


class FeedParsingError(Exception):
	"""Raised when a feed is too malformed to parse."""


class FeedNotModified(Exception):
	"""Raised when the origin answers 304 to a conditional request."""


def _parsed_datetime(parsed) -> datetime:
	"""Convert a feedparser struct_time to local wall-clock time.

	feedparser's `*_parsed` fields are UTC, but `time.mktime` interprets a
	struct_time as *local* time — round-tripping it through mktime/fromtimestamp
	shifts every date by the local UTC offset. `timegm` returns the correct epoch,
	and `fromtimestamp` then renders it in the server's timezone (TZ=Europe/Paris
	in production), which is what every comparison and display expects.
	"""
	return datetime.fromtimestamp(timegm(parsed))


def _retry_delay(failure_count: int) -> int:
	"""Exponential backoff for a feed that has failed `failure_count` times."""
	return min(RETRY_BASE_SECONDS * 2 ** (failure_count - 1), RETRY_MAX_SECONDS)


def _get_client() -> httpx.AsyncClient:
	global _client
	if _client is None:
		_client = httpx.AsyncClient(
			timeout=httpx.Timeout(FEED_TIMEOUT, connect=FEED_CONNECT_TIMEOUT),
			follow_redirects=True,
			headers={'User-Agent': USER_AGENT},
			limits=httpx.Limits(max_connections=MAX_CONCURRENT_FETCHES),
		)
	return _client


async def close_client() -> None:
	"""Close the shared HTTP client, if one was ever opened."""
	global _client
	if _client is not None:
		await _client.aclose()
		_client = None


async def fetch_feed(
	url: str, etag: str | None = None, modified: str | None = None
) -> httpx.Response:
	"""Fetch a feed conditionally. Raises FeedNotModified when unchanged."""
	headers = {}
	if etag:
		headers['If-None-Match'] = etag
	if modified:
		headers['If-Modified-Since'] = modified

	async with _fetch_semaphore:
		response = await _get_client().get(url, headers=headers)

	if response.status_code == 304:
		raise FeedNotModified
	response.raise_for_status()
	return response


async def _detect_paywalled(entries) -> set[str]:
	"""Return links of entries whose article page looks paywalled.

	Only called for `free_only` feeds. It is a best-effort check of the article
	page (the feed itself carries no marker for some sites); a fetch error is
	treated as "free" so a transient failure never hides an article.
	"""
	links: list[str] = []
	for entry in entries:
		link = getattr(entry, 'link', None)
		if link and link not in links:
			links.append(link)
		if len(links) >= PAYWALL_MAX_CHECKS:
			break

	async def check(link: str) -> str | None:
		try:
			async with _fetch_semaphore:
				response = await _get_client().get(
					link, headers={'Accept': 'text/html,application/xhtml+xml'}
				)
			if response.status_code == 200 and PAYWALL_RE.search(response.text):
				return link
		except Exception:
			return None
		return None

	results = await asyncio.gather(*(check(link) for link in links), return_exceptions=True)
	return {result for result in results if isinstance(result, str)}


def _parse_response(response: httpx.Response) -> dict:
	"""Parse already-fetched bytes.

	`content-location` is required: without it feedparser has no base URL, so
	feeds that publish relative entry links leave them unresolved and every
	article link on the page breaks. Content-Type is deliberately not forwarded —
	origins that mislabel feeds as text/html parse fine when feedparser sniffs
	the body itself.
	"""
	return feedparser.parse(
		response.content,
		response_headers={'content-location': str(response.url)},
	)


def _bozo_message(data: dict) -> str:
	return getattr(data.bozo_exception, 'getMessage', lambda: str(data.bozo_exception))()


# Excerpts are stored as plain text so the page never renders third-party markup.
# They are capped to keep the in-memory database (and every regenerated page) small.
EXCERPT_MAX = 400
_TAG_RE = re.compile(r'<[^>]+>')
_WS_RE = re.compile(r'\s+')
# XML 1.0 forbids most C0 control characters; a feed can smuggle them into a
# summary and break the generated RSS feed.
_CTRL_RE = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]')


def _entry_excerpt(entry) -> str | None:
	"""Return a tag-stripped, whitespace-collapsed excerpt for an entry."""
	raw = entry.get('summary') or entry.get('description')
	if not raw and entry.get('content'):
		try:
			raw = entry['content'][0].get('value')
		except (KeyError, IndexError, TypeError):
			raw = None
	if not raw:
		return None

	text = _WS_RE.sub(' ', html.unescape(_CTRL_RE.sub('', _TAG_RE.sub(' ', raw)))).strip()
	if not text:
		return None
	if len(text) > EXCERPT_MAX:
		text = text[:EXCERPT_MAX].rsplit(' ', 1)[0].rstrip() + '…'
	return text


def _entry_image(entry) -> str | None:
	"""Return the entry's lead image URL, if the feed advertises one."""
	candidates = []
	for key in ('media_thumbnail', 'media_content'):
		for media in entry.get(key) or []:
			candidates.append(media.get('url'))
	for enclosure in entry.get('enclosures') or []:
		if str(enclosure.get('type', '')).startswith('image/'):
			candidates.append(enclosure.get('href') or enclosure.get('url'))
	for link in entry.get('links') or []:
		if link.get('rel') == 'enclosure' and str(link.get('type', '')).startswith('image/'):
			candidates.append(link.get('href'))

	for url in candidates:
		if isinstance(url, str) and url.startswith(('http://', 'https://')):
			return url
	return None


class Feed(SQLModel, table=True):
	link: str = Field(primary_key=True)
	domain: str
	title: str
	subtitle: str = Field(default='')
	image: str = Field(default='')
	posts: list['Post'] = Relationship(back_populates='feed')

	# Throttle: max number of posts to keep from this feed
	max_posts: int | None = Field(default=None)

	# Display cap: max posts shown on the homepage (0 = unlimited). Keeps one
	# prolific feed from crowding out the rest; does not affect retention.
	max_display: int | None = Field(default=None)

	# Only keep free/public articles. Filters on the feed's accessPermission tag
	# when present, and otherwise checks the article page for a paywall marker.
	free_only: bool = Field(default=False)

	# Conditional fetching (ETag / Last-Modified)
	etag: str | None = Field(default=None)
	modified: str | None = Field(default=None)

	# Failure tracking
	failure_count: int = Field(default=0)
	last_error: str | None = Field(default=None)
	# Datetimes are intentionally naive local wall-clock values (see
	# `_parsed_datetime`); NaiveDatetime keeps SQLModel from enforcing aware UTC.
	last_success: NaiveDatetime | None = Field(default=None)
	# Earliest time this feed may be fetched again after a failure
	next_retry: NaiveDatetime | None = Field(default=None)

	@classmethod
	async def init_feed(cls, feed_dict: dict):
		"""Register a feed and store the entries from the very same response.

		The initial fetch used to be thrown away after reading title/subtitle/image,
		and the scheduler then re-fetched all 49 feeds immediately — two full passes
		over the network on every start. Storing the entries here means one pass.
		"""
		logger.info('Initializing feed', feed=feed_dict['link'])
		error_msg = None

		try:
			response = await fetch_feed(feed_dict['link'])
			data: dict = await asyncio.to_thread(_parse_response, response)

			if data.bozo:
				bozo_msg = _bozo_message(data)
				logger.warning('Feed has formatting issues', feed=feed_dict['link'], issue=bozo_msg)
				if not hasattr(data, 'feed') or not data.entries:
					raise FeedParsingError(f'Feed too malformed to parse: {bozo_msg}')

			feed = Feed(
				link=getattr(data.feed, 'link', feed_dict['link']),
				domain=getattr(data.feed, 'link', feed_dict['link'])
				.split('/')[2]
				.removeprefix('www.'),
				title=getattr(data.feed, 'title', feed_dict.get('title', 'Unknown')),
				subtitle=getattr(data.feed, 'subtitle', ''),
				image=getattr(getattr(data.feed, 'image', None), 'href', None),
				last_success=datetime.now(),
				failure_count=0,
				etag=response.headers.get('etag'),
				modified=response.headers.get('last-modified'),
			)

			# Override with config values if provided
			for key, value in feed_dict.items():
				if hasattr(feed, key):
					setattr(feed, key, value)

			paywalled: set[str] = set()
			if feed.free_only:
				paywalled = await _detect_paywalled(
					[e for e in data.entries if not e.get('accesspermission')]
				)

			with Session(engine) as session:
				# merge() returns the persistent instance; the feed row has to exist
				# before its posts reference it.
				merged = session.merge(feed)
				session.flush()
				posts_added = merged._store_entries(data, session, paywalled)
				session.commit()

			logger.info('Successfully initialized feed', feed=feed_dict['link'], posts=posts_added)
			return feed

		except (AttributeError, KeyError) as e:
			error_msg = f'Invalid feed structure: {e}'
			logger.error('Invalid feed structure', feed=feed_dict['link'], error=str(e))
		except httpx.HTTPError as e:
			error_msg = f'Connection error: {e}'
			logger.error('Connection failed', feed=feed_dict['link'], error=str(e))
		except FeedParsingError as e:
			error_msg = f'Malformed feed: {e}'
			logger.error('Malformed feed', feed=feed_dict['link'], error=str(e))
		except Exception as e:
			error_msg = f'Unexpected error: {e}'
			logger.error('Unexpected error initializing feed', feed=feed_dict['link'], error=str(e))

		# Save failed feed with error information
		if error_msg:
			try:
				with Session(engine) as session:
					failed_feed = Feed(
						link=feed_dict['link'],
						domain=feed_dict['link'].split('/')[2].removeprefix('www.'),
						title=feed_dict.get('title', 'Unknown'),
						subtitle=feed_dict.get('subtitle', ''),
						image=feed_dict.get('image', ''),
						failure_count=1,
						last_error=error_msg[:500],
						next_retry=datetime.now() + timedelta(seconds=_retry_delay(1)),
					)
					session.merge(failed_feed)
					session.commit()
			except Exception as db_error:
				logger.error(
					'Failed to save error state', feed=feed_dict['link'], error=str(db_error)
				)

		return None

	def _store_entries(
		self, data: dict, session: Session, paywalled: set[str] | None = None
	) -> int:
		"""Merge a parsed feed's entries into `session`.

		Returns how many entries were *new*. A POST that always answers 200 with
		the same items used to count every merge as new, which made the caller
		regenerate every static file on every cycle; only genuine inserts count.
		"""
		posts_added = 0
		# link -> (publication_date, excerpt, image) for posts already stored, so an
		# entry that stops carrying a date stops being re-dated to "now" every cycle.
		existing = {
			link: (pub_date, excerpt, image)
			for link, pub_date, excerpt, image in session.exec(
				select(Post.link, Post.publication_date, Post.excerpt, Post.image).where(
					Post.feed_link == self.link
				)
			).all()
		}

		for entry in data.entries:
			try:
				if not hasattr(entry, 'link') or not hasattr(entry, 'title'):
					logger.warning('Entry missing required fields, skipping', feed=self.title)
					continue

				if self.free_only:
					# Direct tag when the feed provides one…
					if entry.get('accesspermission', 'free') != 'free':
						continue
					# …otherwise the per-article check done by the caller.
					if paywalled and entry.link in paywalled:
						continue

				# Get publication date with fallback chain
				pub_date = None
				if hasattr(entry, 'published_parsed') and entry.published_parsed:
					try:
						pub_date = _parsed_datetime(entry.published_parsed)
					except (ValueError, OverflowError, OSError) as e:
						logger.warning(
							'Invalid published_parsed date', feed=self.title, error=str(e)
						)

				if not pub_date and hasattr(entry, 'updated_parsed') and entry.updated_parsed:
					try:
						pub_date = _parsed_datetime(entry.updated_parsed)
					except (ValueError, OverflowError, OSError) as e:
						logger.warning('Invalid updated_parsed date', feed=self.title, error=str(e))

				is_new = entry.link not in existing
				if not pub_date:
					if is_new:
						pub_date = datetime.now()
						logger.warning(
							'Entry has no valid date, using current time', feed=self.title
						)
					else:
						# Keep the date the post was first stored with, otherwise an
						# undated entry leapfrogs to the top of the page every update.
						pub_date = existing[entry.link][0]

				excerpt = _entry_excerpt(entry)
				image = _entry_image(entry)
				if not is_new:
					# A feed that omits summary/media in a later fetch must not wipe
					# what was already stored.
					prev_excerpt, prev_image = existing[entry.link][1], existing[entry.link][2]
					excerpt = excerpt or prev_excerpt
					image = image or prev_image

				parsed_entry = Post(
					link=entry.link,
					title=entry.title,
					feed_link=self.link,
					publication_date=pub_date,
					excerpt=excerpt,
					image=image,
				)

				session.merge(parsed_entry)
				if is_new:
					existing[parsed_entry.link] = (pub_date, excerpt, image)
					posts_added += 1

			except AttributeError as ae:
				logger.error('Invalid entry structure', feed=self.title, error=str(ae))
				continue
			except Exception as e:
				logger.error('Error processing entry', feed=self.title, error=str(e))
				continue

		return posts_added

	async def update_posts(self) -> bool:
		"""Update posts for this feed. Returns True if new content was added."""
		error_msg = None

		try:
			response = await fetch_feed(self.link, self.etag, self.modified)
			data: dict = await asyncio.to_thread(_parse_response, response)

			if data.bozo:
				bozo_msg = _bozo_message(data)
				logger.warning('Feed has formatting issues', feed=self.link, issue=bozo_msg)
				if not data.entries:
					raise FeedParsingError('Feed returned no entries due to parsing errors')

			paywalled: set[str] = set()
			if self.free_only:
				with Session(engine) as session:
					existing_links = set(
						session.exec(select(Post.link).where(Post.feed_link == self.link)).all()
					)
				paywalled = await _detect_paywalled(
					[
						entry
						for entry in data.entries
						if getattr(entry, 'link', None)
						and not entry.get('accesspermission')
						and entry.link not in existing_links
					]
				)

			with Session(engine) as session:
				posts_added = self._store_entries(data, session, paywalled)

				# Single transaction: commit posts + update feed metadata
				feed = session.get(Feed, self.link)
				if feed:
					feed.last_success = datetime.now()
					feed.failure_count = 0
					feed.last_error = None
					feed.next_retry = None
					feed.etag = response.headers.get('etag')
					feed.modified = response.headers.get('last-modified')

				try:
					session.commit()
					logger.info('Updated posts', feed=self.title, count=posts_added)
					return posts_added > 0
				except Exception as commit_exc:
					logger.error('Session commit failed', feed=self.title, error=str(commit_exc))
					session.rollback()
					raise

		except FeedNotModified:
			logger.debug('Feed not modified, skipping', feed=self.title)
			return False
		except httpx.HTTPError as e:
			error_msg = f'Connection error: {e}'
			logger.error('Connection failed', feed=self.link, error=str(e))
		except FeedParsingError as e:
			error_msg = f'Malformed feed: {e}'
			logger.error('Malformed feed', feed=self.link, error=str(e))
		except Exception as e:
			error_msg = f'Unexpected error: {e}'
			logger.error('Unexpected error in update_posts', feed=self.link, error=str(e))

		if error_msg:
			try:
				with Session(engine) as session:
					feed = session.get(Feed, self.link)
					if feed:
						feed.failure_count += 1
						feed.last_error = error_msg[:500]
						feed.next_retry = datetime.now() + timedelta(
							seconds=_retry_delay(feed.failure_count)
						)
						session.commit()
						logger.warning(
							'Feed failure count incremented',
							feed=self.link,
							count=feed.failure_count,
							retry_at=feed.next_retry.isoformat(),
						)
			except Exception as db_error:
				logger.error('Failed to update error state', feed=self.link, error=str(db_error))

		return False


class Post(SQLModel, table=True):
	__table_args__ = (Index('idx_post_publication_date', 'publication_date'),)

	link: str = Field(primary_key=True)
	title: str
	feed_link: str = Field(foreign_key='feed.link')
	feed: Feed = Relationship(back_populates='posts')
	publication_date: NaiveDatetime
	# Plain-text preview and lead image, both optional and untrusted (third-party).
	excerpt: str | None = Field(default=None)
	image: str | None = Field(default=None)
