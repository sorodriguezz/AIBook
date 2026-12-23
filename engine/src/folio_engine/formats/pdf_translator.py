"""BabelDOC's translator, answered by any of the engine's models.

BabelDOC calls it from its own worker threads and waits; the request itself runs
on the engine's event loop, where it can be cancelled. Only used for models that
are not llama-server, which BabelDOC reaches directly.
"""

import asyncio
import concurrent.futures

from babeldoc.format.pdf.document_il.midend.il_translator_llm_only import BatchParagraph
from babeldoc.format.pdf.document_il.utils.paragraph_helper import (
    is_cid_paragraph, is_placeholder_only_paragraph, is_pure_numeric_paragraph,
)
from babeldoc.translator.translator import BaseTranslator, OpenAITranslator

from ..llm.provider import LanguageModel, ProviderError

# BabelDOC sends at most 200 tokens or 6 paragraphs at a time, which suits a
# local model. Here every request starts a program, so a page goes in one or two.
PAGE_TOKENS = 1800
PAGE_PARAGRAPHS = 40


class EngineTranslator(BaseTranslator):
    name = "aibook"

    def __init__(self, lang_in: str, lang_out: str, client: LanguageModel, identity: dict, loop: asyncio.AbstractEventLoop):
        super().__init__(lang_in, lang_out, ignore_cache=False)
        self.client, self.loop = client, loop
        self.model = str(identity.get("model") or identity.get("provider") or "model")
        self.failure: BaseException | None = None  # the first error that must stop the book
        self._pending: set[concurrent.futures.Future] = set()
        self._closed = False
        for key, value in identity.items():
            self.add_cache_impact_parameters(key, value)

    def do_llm_translate(self, text, rate_limit_params: dict = None):
        if text is None:  # BabelDOC asking whether this translator takes prompts
            return None
        return self._ask([{"role": "user", "content": text}])

    def do_translate(self, text, rate_limit_params: dict = None):
        return self._ask([{"role": "system", "content": f"Translate into {self.lang_out}. Output the translation only."
                                                        " Keep markup such as <style id='1'>…</style> and {v1} as it is."},
                          {"role": "user", "content": text}])

    def _ask(self, messages: list[dict]) -> str:
        if self.failure or self._closed:
            raise self.failure or concurrent.futures.CancelledError()
        future = asyncio.run_coroutine_threadsafe(
            self.client.chat(messages, temperature=0.2, purpose="translation"), self.loop)
        self._pending.add(future)
        try:
            return future.result().text
        except ProviderError as e:
            self.failure = self.failure or e
            raise
        finally:
            self._pending.discard(future)

    def close(self) -> None:
        """Abandon what is being asked, so BabelDOC's threads can end."""
        self._closed = True
        for future in list(self._pending):
            future.cancel()

    # The same markup as with a local model, so saved translations fit either.
    get_formular_placeholder = OpenAITranslator.get_formular_placeholder
    get_rich_text_left_placeholder = OpenAITranslator.get_rich_text_left_placeholder
    get_rich_text_right_placeholder = OpenAITranslator.get_rich_text_right_placeholder


def process_page(self, page, executor, pbar=None, tracker=None, executor2=None, translated_ids=None):
    """ILTranslatorLLMOnly.process_page (BabelDOC 0.6.4) with larger batches."""
    self.translation_config.raise_if_cancelled()
    fonts, xobj_fonts = self._build_font_maps(page)
    shared = self.translation_config.shared_context_cross_split_part
    waiting, tokens = [], 0

    def send():
        nonlocal waiting, tokens
        if not waiting:
            return
        self.mid += 1
        executor.submit(self.translate_paragraph, BatchParagraph(waiting, [page] * len(waiting), tracker), pbar, fonts,
                        xobj_fonts, shared.first_paragraph, shared.recent_title_paragraph, executor2,
                        priority=1048576 - tokens, paragraph_token_count=tokens, mp_id=self.mid)
        waiting, tokens = [], 0

    for paragraph in page.pdf_paragraph:
        if id(paragraph) in translated_ids or paragraph.debug_id is None or paragraph.unicode is None:
            continue
        if (is_cid_paragraph(paragraph) or len(paragraph.unicode) < self.translation_config.min_text_length
                or is_pure_numeric_paragraph(paragraph) or is_placeholder_only_paragraph(paragraph)):
            if pbar:
                pbar.advance(1)
            continue
        size = self.calc_token_count(paragraph.unicode)
        if waiting and tokens + size > PAGE_TOKENS:
            send()
        tokens += size
        waiting.append(paragraph)
        translated_ids.add(id(paragraph))
        if paragraph.layout_label == "title":
            self.shared_context_cross_split_part.recent_title_paragraph = (
                self.shared_context_cross_split_part.snapshot_title_paragraph(paragraph))
        if len(waiting) >= PAGE_PARAGRAPHS:
            send()
    send()
