"""기존 기록 응답의 원문/근거를 유지하면서 실제 최초 TXT 양식에 넣는 회귀 테스트 도우미."""
from pathlib import Path

from core.planning_logic import review_segments
from storage.file_reader import read_document
from storage.template_validator import validate_initial_document

FORM = Path(__file__).resolve().parents[1] / 'templates' / 'planning_initial_input.txt'


def recorded_form(tmp_path, source):
    # 자연어 원문을 재작성하면 녹화된 의미 검토 근거까지 바뀐다. 원문은 그대로 보존한다.
    form = FORM.read_text(encoding='utf-8-sig').replace('요약: ', '요약:\n' + source, 1)
    path = tmp_path / 'initial_form.txt'
    path.write_text(form, encoding='utf-8')
    document = read_document(str(path))
    validate_initial_document(document)
    return document


class RecordedSourceRefs:
    def __init__(self, original, submitted=None):
        self.original = review_segments(original)
        self.segments = review_segments(original if submitted is None else submitted)
        matches = [i for i in range(len(self.segments))
                   if self.segments[i:i + len(self.original)] == self.original]
        assert len(matches) == 1, '기록된 원문의 모든 문장과 순서가 보존되어야 한다.'
        self.offset = matches[0]

    def ref(self, index):
        assert 0 <= index < len(self.original)
        return index + self.offset

    def issue(self, issue):
        return issue.model_copy(update={'source_indices': [self.ref(i) for i in issue.source_indices]})
