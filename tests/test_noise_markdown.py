from search_scrape.extractor import (
    MarkdownifyConverter,
    SimpleHtmlCleaner,
    TrafilaturaHtmlCleaner,
)


def test_noise_removed_and_links_preserved():
    html = """
    <html><head><title>T</title></head>
    <body>
      <nav>menu</nav>
      <main>
        <p>hello <a href="https://x">link</a></p>
        <img src="x.png"/>
      </main>
      <footer>footer</footer>
    </body></html>
    """
    title, cleaned = SimpleHtmlCleaner().clean(html)
    assert title == "T"
    assert "menu" not in cleaned
    assert "footer" not in cleaned
    assert 'href="https://x"' in cleaned
    assert "img" not in cleaned


def test_links_can_be_unwrapped():
    html = """
    <html><head><title>T</title></head>
    <body><main><p>hello <a href="https://x">link</a></p></main></body></html>
    """
    _, cleaned = SimpleHtmlCleaner(include_links=False).clean(html)
    assert "href" not in cleaned
    assert "link" in cleaned


def test_noise_token_matching_does_not_remove_download():
    html = """
    <html><head><title>T</title></head>
    <body><main>
      <div id="download">keep me</div>
      <div class="ad-slot">remove me</div>
      <p>article body</p>
    </main></body></html>
    """
    _, cleaned = SimpleHtmlCleaner().clean(html)
    assert "keep me" in cleaned
    assert "remove me" not in cleaned


def test_trafilatura_cleaner_extracts_main_content():
    html = """
    <html>
      <head>
        <title>Site title</title>
        <meta property="og:title" content="OG title">
      </head>
      <body>
        <nav>site menu</nav>
        <article>
          <h1>Article title</h1>
          <p>This is the first paragraph of the article body. It has enough
             text for main-content detection to work correctly.</p>
          <p>This is the second paragraph with an
             <a href="https://example.com/reference">external link</a>.</p>
        </article>
        <footer>site footer</footer>
      </body>
    </html>
    """
    title, cleaned = TrafilaturaHtmlCleaner().clean(html)
    markdown = MarkdownifyConverter().convert(cleaned)

    assert title == "OG title"
    assert "first paragraph" in markdown
    assert "second paragraph" in markdown
    assert "https://example.com/reference" in markdown
    assert "site menu" not in markdown
    assert "site footer" not in markdown
