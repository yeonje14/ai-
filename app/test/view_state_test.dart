import 'package:flutter_test/flutter_test.dart';
import 'package:trinity_app/api/analysis_api.dart';
import 'package:trinity_app/api/mock_api.dart';
import 'package:trinity_app/api/models.dart';
import 'package:trinity_app/view_state.dart';

AnalysisResult r(Map<String, dynamic> j) =>
    AnalysisResult.fromJson({'analysis_id': 'a', 'youtube_video_id': 'v', 'job_status': 'finished', ...j});

void main() {
  test('부분 성공 상태에는 짧은 구간을 제외한 검사 수를 표시한다', () {
    final axis = AxisResult.fromJson({
      'status': 'partial',
      'segments': [
        {'status': 'completed'},
        {'status': 'insufficient_input', 'reason_code': 'no_scene_meets_min_track'},
        {'status': 'insufficient_input', 'reason_code': 'segment_too_short'},
      ],
    });
    expect(axis.status, AxisStatus.partial);
    expect(axisStatusLabel(axis), '일부 구간만 검사됨 (검사 1/2 구간)');
  });
  test('다운로드 보류 원인을 어르신이 읽을 수 있는 문구로 매핑한다', () {
    for (final code in [
      'download_blocked', 'video_removed', 'video_private', 'age_restricted',
      'video_too_long', 'live_not_supported', 'download_network_error',
      'no_suitable_format', 'download_failed',
    ]) {
      expect(reasonText(code), isNotEmpty, reason: code);
    }
    expect(reasonText('video_too_long'), contains('30분 이하'));
  });
  group('resolveScreen', () {
    final cases = <(Map<String, dynamic>, ScreenKind)>[
      ({'analysis_status': 'completed', 'verdict_status': 'assessed', 'verdict_label': 'suspicious_signals'}, ScreenKind.suspicious),
      ({'analysis_status': 'completed', 'verdict_status': 'assessed', 'verdict_label': 'low_suspicion'}, ScreenKind.low),
      ({'analysis_status': 'partial', 'verdict_status': 'assessed', 'verdict_label': 'low_suspicion'}, ScreenKind.low),
      ({'analysis_status': 'partial', 'verdict_status': 'abstained'}, ScreenKind.abstained),
      ({'analysis_status': 'completed', 'verdict_status': 'abstained'}, ScreenKind.abstained),
      ({'analysis_status': 'analysis_unavailable', 'verdict_status': 'abstained'}, ScreenKind.unavailable),
      ({'analysis_status': 'out_of_scope', 'verdict_status': 'not_applicable'}, ScreenKind.outOfScope),
      ({'analysis_status': 'unsupported', 'verdict_status': 'not_applicable'}, ScreenKind.outOfScope),
      ({'analysis_status': 'insufficient_quality', 'verdict_status': 'not_applicable'}, ScreenKind.outOfScope),
      ({'analysis_status': 'unsupported', 'verdict_status': 'abstained', 'reason_code': 'live_not_supported'}, ScreenKind.abstained),
      ({'analysis_status': 'insufficient_quality', 'verdict_status': 'abstained', 'reason_code': 'mouth_unmeasurable'}, ScreenKind.abstained),
      ({'job_status': 'failed', 'reason_code': 'timeout'}, ScreenKind.jobFailed),
      ({'job_status': 'cancelled'}, ScreenKind.jobFailed),
    ];
    for (final (json, expected) in cases) {
      test('$json → ${expected.name}', () {
        expect(resolveScreen(r(json), allowVerdictLabels: true), expected);
      });
    }

    test('라벨 없는 assessed는 판단 보류다. 점수가 높아도 낮아도 그렇다', () {
      for (final score in [0.99, 0.01, null]) {
        final res = r({'analysis_status': 'completed', 'verdict_status': 'assessed', 'overall_score': score});
        expect(resolveScreen(res, allowVerdictLabels: true), ScreenKind.abstained);
      }
    });

    test('모르는 라벨·모르는 상태는 판단 보류다', () {
      expect(
        resolveScreen(r({'analysis_status': 'completed', 'verdict_status': 'assessed', 'verdict_label': 'real'}),
            allowVerdictLabels: true),
        ScreenKind.abstained,
      );
      expect(
        resolveScreen(r({'analysis_status': 'something_new', 'verdict_status': 'something_new'}),
            allowVerdictLabels: true),
        ScreenKind.abstained,
      );
      expect(resolveScreen(r({}), allowVerdictLabels: true), ScreenKind.abstained);
    });

    test('abstained에 라벨이 붙어 와도 발견·낮음으로 보이지 않는다', () {
      final res = r({'analysis_status': 'completed', 'verdict_status': 'abstained', 'verdict_label': 'low_suspicion'});
      expect(resolveScreen(res, allowVerdictLabels: true), ScreenKind.abstained);
    });

    test('실제 서버 모드에서는 라벨이 와도 판단 보류다', () {
      for (final s in [MockScenario.suspicious, MockScenario.low]) {
        final res = AnalysisResult.fromJson(mockResultJson(s, 'x'));
        expect(resolveScreen(res, allowVerdictLabels: false), ScreenKind.abstained);
      }
      // 접근 불가·대상 아님은 모드와 무관하다
      expect(
        resolveScreen(AnalysisResult.fromJson(mockResultJson(MockScenario.unavailable, 'x')), allowVerdictLabels: false),
        ScreenKind.unavailable,
      );
    });

    test('접근 불가는 판정 상태보다 먼저 본다', () {
      final res = r({'analysis_status': 'analysis_unavailable', 'verdict_status': 'assessed', 'verdict_label': 'low_suspicion'});
      expect(resolveScreen(res, allowVerdictLabels: true), ScreenKind.unavailable);
    });
  });

  test('단계 이름은 서버의 여덟 단계를 모두 덮는다', () {
    expect(stageLabels.keys.toList(), stageOrder);
    for (final label in stageLabels.values) {
      expect(label.contains('%'), isFalse);
      expect(RegExp(r'\d').hasMatch(label), isFalse);
    }
  });

  test('문구 도우미', () {
    expect(formatDuration(65.9), '1분 5초');
    expect(formatDuration(20), '20초');
    expect(metricText(null), '값 없음');
    expect(metricText(0), '0.00');
    expect(coverageCaption(null), '분석한 구간이 기록되지 않았습니다.');
    expect(coverageCaption(const Coverage(videoDurationSec: 60, analyzedDurationSec: 0.3)),
        '실제로 측정한 시간은 0.3초입니다.');
    expect(formatClock(272), '4:32');
    expect(formatClock(5), '0:05');
    expect(coverageCaption(const Coverage(videoDurationSec: 60, analyzedDurationSec: 20)),
        '영상 1분 0초 가운데 20초를 분석했습니다.');
    expect(reasonText('no_valid_fusion_model'), '여러 검사 결과를 모아 영상이 진짜인지 판단할 기준이 아직 없어요.');
    expect(reasonText('gate_timeout'), '정해진 시간 안에 말하는 구간을 찾는 검사를 마치지 못했어요.');
    expect(reasonText('made_up_code'), isNull);
    expect(reasonText('mouth_unmeasurable'), '얼굴이 작거나 가려져서 입 움직임을 잴 수 없었습니다. 그래서 판단을 보류합니다.');
    for (final kind in ApiErrorKind.values) {
      expect(apiErrorText(ApiException(kind)), isNotEmpty);
    }
  });

  test('요청 상태의 말: 화면 종류와 판정 표시가 어긋나지 않는다', () {
    expect(verdictText(ScreenKind.suspicious), '판정함');
    expect(verdictText(ScreenKind.low), '판정함');
    expect(verdictText(ScreenKind.abstained), '보류');
    expect(verdictText(ScreenKind.unavailable), '보류');
    expect(verdictText(ScreenKind.outOfScope), '적용 대상 아님');
    for (final s in JobStatus.values) {
      expect(jobStatusText[s], isNotNull);
    }
    for (final s in AnalysisStatus.values) {
      expect(analysisStatusLabel[s], isNotNull);
    }
  });

  test('없는 점수는 null로 남는다', () {
    final res = AnalysisResult.fromJson(mockResultJson(MockScenario.unavailable, 'x'));
    expect(res.overallScore, isNull);
    expect(res.axes['signal']!.rawScore, isNull);
    expect(res.axes['alignment']!.lseC, isNull);
    expect(res.coverage!.videoDurationSec, isNull);
    expect(res.verdictLabel, isNull);
  });
}
