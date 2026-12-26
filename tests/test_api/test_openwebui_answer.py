"""Sauron's answer in the form stock Open WebUI shows natively."""
import json
import re

import pytest

from src.api.openwebui import answer_parts, source_events
from src.citations import numbered_citations
from src.config import settings
from src.figures.service import answer_images
from src.retrieval.models import Citation
from tests.test_figures.test_figures import figures_root, populated  # noqa: F401


def cite(evidence_id, **values):
    return Citation(**{"doc_id": "doc-1", "filename": "topology.pdf", "doc_type": "pdf", "chunk_index": 0,
                       "snippet": "Each edge has two transports.", "relevance": 1.0, "evidence_id": evidence_id, **values})


def test_numbers_match_the_source_order():
    assert numbered_citations('Up [E7]. Down [E2][E7].', [cite('E7'), cite('E2')]) == 'Up [1]. Down [2][1].'


def test_literal_brackets_do_not_become_sources():
    answer = 'Use interface [3] `x[1]` and [a link](/x) [E7].\n```\nport[2]\n```'
    assert numbered_citations(answer, [cite('E7')]) == 'Use interface \\[3] `x[1]` and [a link](/x) [1].\n```\nport[2]\n```'


def test_older_answers_that_cite_by_number_keep_working():
    assert numbered_citations('Up [2], not [3].', [cite(''), cite('')]) == 'Up [2], not \\[3].'


def test_source_event_has_name_and_passage_but_no_address():
    citation = cite('E7', filename='https://wiki.example/a', page=12, source_url='https://wiki.example/a')
    event = source_events([citation])[0]
    assert event['event']['type'] == 'source'
    data = event['event']['data']
    assert data['source']['name'].startswith('wiki.example/a') and 'page 12' in data['source']['name']
    assert data['document'] == ['Each edge has two transports.']
    assert 'http' not in json.dumps(event)


def test_two_passages_from_one_file_stay_two_sources():
    ids = [e['event']['data']['metadata'][0]['source'] for e in source_events([cite('E1'), cite('E2'), cite('E2')])]
    assert len(set(ids)) == 3


def names(*citations):
    found = [e['event']['data'] for e in source_events(list(citations))]
    assert all(d['source']['name'] == d['metadata'][0]['name'] for d in found)
    return [d['source']['name'] for d in found]


def test_every_source_has_its_own_name():
    """Open WebUI labels [n] with the nth different name, so a repeat would shift the rest."""
    same = dict(filename='runbook.pdf', page=4)
    assert names(cite('E1', **same), cite('E2', **same), cite('E3', filename='design.pdf', page=1), cite('E4', **same)) == [
        'runbook.pdf — page 4', 'runbook.pdf — page 4 (2)', 'design.pdf — page 1', 'runbook.pdf — page 4 (3)']


@pytest.mark.parametrize('filename', [
    'http-proxy-guide.pdf', 'httpd.conf', 'HTTPS_inspection.pdf', 'http://https-guide.pdf', 'https://http://x', 'http://'])
def test_no_source_name_starts_like_a_web_address(filename):
    """Open WebUI asks an outside site for an icon when a name starts with http."""
    name = names(cite('E1', filename=filename))[0]
    assert not name.lower().startswith('http') and name


@pytest.mark.asyncio
async def test_nothing_in_an_answer_or_passage_loads_from_another_site():
    text = ('Up [E1]. ![x](https://evil.example/a.png) ![y][ref] <img src="https://evil.example/b">'
            '<VIDEO src="https://evil.example/c"></VIDEO> <iframe src="https://evil.example/d"></iframe>\n\n'
            '[ref]: https://evil.example/e.png')
    citation = cite('E1', snippet=text)
    shown = ''.join(await answer_parts(text, [citation], [], ['network'], None))
    passage = source_events([citation])[0]['event']['data']['document'][0]
    for result in (shown, passage):
        assert '![' not in result
        assert not re.search(r'<\s*(img|video|iframe)', result, re.IGNORECASE)
        assert '[x](https://evil.example/a.png)' in result  # Still readable, as a link.
    assert shown.startswith('Up [1].')


def test_exclamation_before_a_citation_is_kept():
    from src.api.openwebui import without_outside_media
    assert without_outside_media('It works![E1] `a != b` a < b') == 'It works![E1] `a != b` a < b'


async def illustrated(tmp_path, groups=("network",)):
    store, _ = await populated(tmp_path)
    citations = [cite('E1', figure_id='p1-fig-001'), cite('E2')]
    images = await answer_images("Show the topology", citations, ["network"], store)
    assert len(images) == 1
    return await answer_parts('One [E1].\n\nTwo [E2].', citations, images, list(groups), store), store


@pytest.mark.asyncio
async def test_each_diagram_is_one_part_after_its_paragraph(tmp_path, figures_root, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, 'openwebui_inline_diagrams', True)
    parts, store = await illustrated(tmp_path)
    assert [p.strip()[:8] for p in parts] == ['One [1].', '![Branch', 'Two [2].']
    assert re.fullmatch(r'!\[[^\n]*\]\(data:image/png;base64,[A-Za-z0-9+/=]+\)', parts[1].strip())
    # Joined back together it is ordinary Markdown with the diagram on its own line.
    assert '\n\n![Branch' in ''.join(parts) and ')\n\nTwo' in ''.join(parts)
    await store.engine.dispose()


@pytest.mark.asyncio
async def test_diagram_the_user_can_no_longer_read_is_left_out(tmp_path, figures_root, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, 'openwebui_inline_diagrams', True)
    parts, store = await illustrated(tmp_path, groups=("sales",))
    assert ''.join(parts) == 'One [1].\n\nTwo [2].'
    await store.engine.dispose()


@pytest.mark.asyncio
async def test_setting_off_sends_no_image_data(tmp_path, figures_root, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, 'figure_public_base_url', '')
    assert settings.openwebui_inline_diagrams is False
    parts, store = await illustrated(tmp_path)
    assert ''.join(parts) == 'One [1].\n\nTwo [2].'
    await store.engine.dispose()


@pytest.mark.asyncio
async def test_setting_off_keeps_expiring_links_when_configured(tmp_path, figures_root, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, 'figure_public_base_url', 'https://sauron.example')
    monkeypatch.setattr(settings, 'figure_link_signing_secret', 's' * 40)
    parts, store = await illustrated(tmp_path)
    text = ''.join(parts)
    assert '](https://sauron.example/api/v1/figure-links/s_' in text and 'data:image' not in text
    await store.engine.dispose()


@pytest.mark.asyncio
async def test_answer_without_diagrams_is_one_part(tmp_path):
    assert await answer_parts('Up [E7].', [cite('E7')], [], ['network'], None) == ['Up [1].']
