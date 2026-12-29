import pytest

from src.citations import citation_label, citation_markdown, citation_url, render_citations, CitationStream
from src.retrieval.models import Citation


def source(**changes):
    return Citation(**{
        'doc_id': 'd1', 'filename': 'deployment-guide.pdf', 'doc_type': 'pdf',
        'chunk_index': 12, 'page': 7, 'section_title': 'Security and Compliance',
        'snippet': 'FIPS mode is enabled.', 'relevance': .9,
        'evidence_id': 'E6c6a058d49b3', **changes,
    })


def test_filename_first_repeated_refs_link_to_exact_local_passage_without_mutation():
    c = source()
    original = c.model_dump()
    answer = 'FIPS [E6c6a058d49b3]. Encryption [E6c6a058d49b3].'
    rendered = render_citations(answer, [c], local_links=True)
    assert rendered.count('[deployment-guide.pdf — page 7, Security and Compliance](#citation-1)') == 2
    assert c.model_dump() == original
    assert '[E6c6a058d49b3]' in answer
    assert render_citations(rendered, [c], local_links=True) == rendered


def test_no_invented_urls_and_fallback_descriptors():
    assert citation_url(source()) == ''
    assert citation_label(source(page=None, section_title=None)) == 'deployment-guide.pdf — passage 13'
    assert 'derived summary' in citation_label(source(source_kind='derived'))
    assert 'query result' in citation_label(source(source_kind='query_result', page=None, section_title=None))
    assert 'slide 3, diagram' in citation_label(source(page=None, slide=3, figure_id='hidden-hash', section_title=None))


def test_a_passage_across_a_page_break_names_both_pages():
    assert citation_label(source(page=4, page_end=5, section_title=None)) == 'deployment-guide.pdf — pages 4–5'
    assert citation_label(source(page=4, page_end=4, section_title=None)) == 'deployment-guide.pdf — page 4'
    opened = citation_url(source(page=4, page_end=5, source_url='https://docs.test/guide.pdf'))
    assert opened == 'https://docs.test/guide.pdf#page=4'


def test_distinct_documents_and_passages_get_distinct_targets():
    a, b = source(), source(doc_id='d2', page=8, evidence_id='Eother')
    rendered = render_citations('First [E6c6a058d49b3], second [Eother].', [a,b], local_links=True)
    assert '#citation-1' in rendered and '#citation-2' in rendered
    assert 'page 7' in rendered and 'page 8' in rendered


@pytest.mark.parametrize('url', ['javascript:alert(1)', 'data:text/html,bad', 'file:///tmp/a.pdf', '//example.com', 'https://user:password@docs.test/a.pdf', 'https://docs.test/\nx', 'https://docs.test/\\evil'])
def test_unsafe_source_urls_never_become_links(url):
    c = source(source_url=url)
    assert citation_url(c) == ''
    assert '](' not in citation_markdown(c)


def test_source_url_pdf_page_and_markdown_escaping():
    c = source(filename='[bad](x)<img>.pdf', source_url='https://docs.test/a(b).pdf')
    assert citation_url(c) == 'https://docs.test/a%28b%29.pdf#page=7'
    assert '<img>' not in citation_markdown(c)
    assert r'\[bad\]' in citation_markdown(c)
    assert citation_url(source(source_url='https://docs.test/a.pdf#section')) == 'https://docs.test/a.pdf#section'


def test_literal_code_existing_links_unknown_ids_and_ordinals():
    c = source()
    literal = '`[E6c6a058d49b3]`\n```text\n[E6c6a058d49b3]\n```\n[Example](https://example.com) [Eunknown]'
    assert render_citations(literal, [c]) == literal
    assert render_citations('[1]', [source(evidence_id='')]).startswith('[deployment-guide.pdf')
    assert render_citations('[1]', [c]) == '[1]'  # Never reinterpret arbitrary numbers as canonical IDs.


def test_stream_citation_split_at_every_character_and_literal_fences():
    c = source()
    answer = 'FIPS [E1].\n```text\n[E1]\n```\nMore [E1].'
    expected = render_citations(answer, [c], aliases={'E1': c.evidence_id})
    for split in range(len(answer)+1):
        stream = CitationStream([c], aliases={'E1':c.evidence_id})
        assert stream.feed(answer[:split]) + stream.feed(answer[split:]) + stream.feed('', final=True) == expected


def test_side_by_side_citations_are_not_mistaken_for_a_link():
    from src.figures.presentation import inline_images
    sources = [{'filename': 'a.pdf', 'page': 1, 'evidence_id': 'Eaa1'}, {'filename': 'b.pdf', 'page': 2, 'evidence_id': 'Ebb2'},
               {'filename': 'c.pdf', 'page': 3, 'evidence_id': 'Ecc3'}]
    assert render_citations('Up [Eaa1][Ebb2][Ecc3].', sources) == 'Up [a.pdf \u2014 page 1][b.pdf \u2014 page 2][c.pdf \u2014 page 3].'
    # Beside other brackets too: the raw evidence ID must never reach the reader.
    assert render_citations('Port [3][Eaa1], [detail][Eaa1].', sources) == (
        'Port [3][a.pdf — page 1], [detail][a.pdf — page 1].')
    # A real reference-style link is still left alone.
    assert render_citations('See [the guide][manual].', sources) == 'See [the guide][manual].'
    figure = {'doc_id': 'd', 'figure_id': 'f', 'caption': 'Map', 'evidence_ids': ['Ebb2'], 'inline_url': 'https://x/i'}
    assert inline_images('Up [Eaa1][Ebb2].', [figure]) == 'Up [Eaa1][Ebb2].\n\n![Map](https://x/i)'


@pytest.mark.parametrize('answer, expected', [
    # Only the last bracket is escaped: Open WebUI breaks the line before any \\[
    # and reads \\[3\\] as mathematics.
    ('Use port[3].', 'Use port[3\\].'),
    ('VLANs [10, 20] and [1,2]', 'VLANs [10, 20\\] and [1,2\\]'),
    ('Slots [3][4] are free [Eaa1].', 'Slots [3\\][4\\] are free [1].'),
    ('Port [3][Eaa1] and [Eaa1][3].', 'Port [3\\][1] and [1][3\\].'),
    ('See [detail][Eaa1].', 'See [detail][1].'),
    ('On [Ethernet1] or [eth0]', 'On [Ethernet1] or [eth0]'),
    ('`x[1]` and [3](https://x.example) and\n```\nport[2]\n```', '`x[1]` and [3](https://x.example) and\n```\nport[2]\n```'),
])
def test_numbered_citations_only_link_real_sources(answer, expected):
    from src.citations import numbered_citations
    assert numbered_citations(answer, [{'filename': 'a.pdf', 'evidence_id': 'Eaa1'}]) == expected


@pytest.mark.parametrize('block', [
    '1. Configure it [Eaa1]:\n```\nconf t\n\ninterface ge0/0\n```',
    '1. Configure it [Eaa1]:\n   ~~~~text\n   a\n\n   ~~~\n\n   b\n   ~~~~',
])
def test_diagram_is_never_placed_inside_a_code_block(block):
    from src.figures.presentation import inline_images
    figure = {'doc_id': 'd', 'figure_id': 'f', 'caption': 'Map', 'evidence_ids': ['Eaa1'], 'inline_url': 'https://x/i'}
    assert inline_images(block + '\n\nNext.', [figure]) == block + '\n\n![Map](https://x/i)\n\nNext.'
    assert inline_images(block, [figure]) == block + '\n\n![Map](https://x/i)'
