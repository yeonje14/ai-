import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:trinity_app/api/mock_api.dart';
import 'package:trinity_app/api/models.dart';
import 'package:trinity_app/design/tokens.dart';
import 'package:trinity_app/design/widgets.dart';
import 'package:trinity_app/screens/detail_screen.dart';
import 'package:trinity_app/screens/guide_screen.dart';
import 'package:trinity_app/screens/input_screen.dart';
import 'package:trinity_app/screens/progress_screen.dart';
import 'package:trinity_app/screens/result_screen.dart';
import 'package:trinity_app/view_state.dart';

import 'helpers.dart';

const band = '모델 미연결 · 가상 데이터';
const light = TPalette.dark;
void noop() {}

Widget result(ScreenKind kind, MockScenario s) =>
    ResultScreen(kind: kind, result: mockResult(s), onShowDetail: noop, onRestart: noop);

/// 모든 화면. 이름 → 위젯.
Map<String, Widget> screens() => {
      '홈(mock)': InputScreen(onSubmit: (_) {}, mockScenario: MockScenario.abstained, onMockScenarioChanged: (_) {}),
      '홈(오류)': InputScreen(onSubmit: (_) {}, errorText: 'YouTube 영상 주소가 아닙니다. youtube.com 또는 youtu.be 주소를 넣어 주세요.'),
      '분석 중': ProgressScreen(
        state: const JobState(jobStatus: JobStatus.processing, stage: 'waverep', completedStages: ['validating', 'access_check', 'preprocessing']),
        pollWarning: '연결이 끊겼어요',
        onRestart: noop,
      ),
      '의심 신호 발견': result(ScreenKind.suspicious, MockScenario.suspicious),
      '의심 신호 낮음': result(ScreenKind.low, MockScenario.low),
      '판단 보류': result(ScreenKind.abstained, MockScenario.abstained),
      '판단 근거 상세': DetailScreen(result: mockResult(MockScenario.abstained), onBack: noop),
      '판단 근거 상세(값 없음)': DetailScreen(result: mockResult(MockScenario.unavailable), onBack: noop),
      '영상 접근 불가': result(ScreenKind.unavailable, MockScenario.unavailable),
      '분석 대상 아님': result(ScreenKind.outOfScope, MockScenario.outOfScope),
      '작업 실패': ProgressScreen(
        state: const JobState(jobStatus: JobStatus.failed, completedStages: ['validating']),
        failureReasonCode: 'timeout',
        onRestart: noop,
      ),
      '이용 안내': GuideScreen(onStart: noop),
    };

Future<void> scrollToEnd(WidgetTester tester) async {
  await tester.drag(find.byType(SingleChildScrollView), const Offset(0, -8000));
  await tester.pump();
}

void main() {
  testWidgets('적합 0초와 측정 길이 미기록인 합성 사례에서 진위 판단을 적용하지 않는다', (tester) async {
    final json = mockResultJson(MockScenario.outOfScope, 'test-scope');
    json['reason_code'] = 'no_mouth_movement';
    json['coverage'] = {'video_duration_sec': 21, 'eligible_duration_sec': 0, 'analyzed_duration_sec': null};
    json['axes'] = {for (final name in ['signal', 'physics', 'alignment'])
      name: {'status': 'insufficient_input', 'reason_code': 'no_mouth_movement'}};
    final res = AnalysisResult.fromJson(json);
    await pumpScreen(tester, ResultScreen(kind: resolveScreen(res, allowVerdictLabels: false),
      result: res, onShowDetail: noop, onRestart: noop), size: const Size(360, 640), scale: 2);
    expect(find.text('적용 대상 아님'), findsOneWidget);
    expect(find.textContaining('세 가지 신호를 측정하지 않았어요'), findsOneWidget);
    expect(find.text('실제로 측정한 길이를 확인할 수 없습니다.'), findsOneWidget);
    expect(find.textContaining('비교 기준 준비 중 → 판단 보류'), findsNothing);
    expect(find.byKey(const ValueKey('coverage-segment')), findsNothing);
  });
  testWidgets('합계만 있는 화면 무늬와 실제 시각이 있는 입과 소리를 따로 표시한다', (tester) async {
    final json = mockResultJson(MockScenario.abstained, 'test-times');
    json['coverage'] = {'video_duration_sec': 20, 'analyzed_duration_sec': 4.125};
    json['axes']['alignment'] = {'status': 'partial', 'segments': [
      {'status':'completed', 'start_sec': 8.5, 'end_sec': 11.25},
      {'status':'error', 'start_sec': 13, 'end_sec': 16},
    ]};
    await pumpScreen(tester, DetailScreen(result: AnalysisResult.fromJson(json), onBack: noop));
    expect(find.textContaining('4.125초'), findsWidgets);
    expect(find.text('입과 소리 측정 시각 · 0:08.5–0:11.25'), findsOneWidget);
    expect(find.byKey(const ValueKey('coverage-segment')), findsOneWidget);
  });

  testWidgets('한 축이 실패해도 성공한 축의 측정 영역을 요약과 상세에 표시한다', (tester) async {
    final json = mockResultJson(MockScenario.abstained, 'areas');
    json['axes'] = {
      'signal': {'status': 'completed'},
      'physics': {'status': 'completed'},
      'alignment': {'status': 'error', 'reason_code': 'tracking_failed'},
    };
    final res = AnalysisResult.fromJson(json);
    for (final screen in [
      ResultScreen(kind: ScreenKind.abstained, result: res, onShowDetail: noop, onRestart: noop),
      DetailScreen(result: res, onBack: noop),
    ]) {
      await pumpScreen(tester, screen);
      expect(find.text('화면 가운데의 무늬를 살펴봤어요.'), findsOneWidget);
      expect(find.text('화면 전체에서 점들이 어떻게 움직였는지 살펴봤어요.'), findsOneWidget);
      expect(find.text('얼굴의 움직임'), findsNothing);
      expect(find.textContaining('입술 움직임과 소리의 시점을 살펴봤어요'), findsNothing);
    }
  });
  testWidgets('선택 창과 실제 측정 길이를 따로 표시한다', (tester) async {
    for (final (done, caption) in <(double?, String)>[
      (null, '실제로 측정한 길이를 확인할 수 없습니다.'),
      (0, '실제로 측정한 시간은 0초입니다.'),
      (4, '영상 3분 20초 가운데 4초를 분석했습니다.'),
    ]) {
      final json = mockResultJson(MockScenario.abstained, 'window');
      json['reason_code'] = done == null ? 'gate_timeout' : null;
      json['explanations'] = [{
        'template_id': 'ANALYSIS_WINDOW', 'reason_code': 'unvalidated_condition',
        'message': '전체 3분 20초 중 70~130초를 분석했습니다.',
      }, if (done == 4) {
        'template_id': 'GATE_ELIGIBLE_SEGMENT', 'reason_code': 'unvalidated_condition',
        'message': 'Gate 적합 구간: 80~100초.',
      }];
      json['coverage'] = {'video_duration_sec': 200, 'analyzed_duration_sec': done,
        'analyzed_segments': [if (done == 4) {'start_sec': 81, 'end_sec': 85}]};
      final res = AnalysisResult.fromJson(json);
      for (final screen in [
        ResultScreen(kind: ScreenKind.abstained, result: res, onShowDetail: noop, onRestart: noop),
        DetailScreen(result: res, onBack: noop),
      ]) {
        await pumpScreen(tester, screen);
        expect(find.text('전체 3분 20초 중 70~130초를 검사 대상으로 골랐습니다.'), findsOneWidget);
        expect(find.text(caption), findsOneWidget);
        expect(find.textContaining('70~130초를 분석했습니다'), findsNothing);
        if (done == 4) {
          expect(find.textContaining('1:21–1:25'), findsOneWidget);
          expect(find.text('시간 막대는 화면 가운데의 무늬를 측정한 구간을 보여줘요.'), findsOneWidget);
          expect(find.textContaining('80~100초'), screen is DetailScreen ? findsOneWidget : findsNothing);
        }
      }
    }
  });
  testWidgets('SyncNet 부분 검사 수를 결과 요약과 상세에 표시한다', (tester) async {
    final json = mockResultJson(MockScenario.abstained, 'partial-syncnet');
    json['axes'] = {
      'alignment': {
        'status': 'partial',
        'segments': [
          {'status': 'completed'},
          {'status': 'insufficient_input', 'reason_code': 'sync_search_boundary'},
          {'status': 'insufficient_input', 'reason_code': 'segment_too_short'},
        ],
      },
    };
    final res = AnalysisResult.fromJson(json);
    for (final screen in [
      ResultScreen(kind: ScreenKind.abstained, result: res, onShowDetail: noop, onRestart: noop),
      DetailScreen(result: res, onBack: noop),
    ]) {
      await pumpScreen(tester, screen);
      expect(find.text('확인 상태 · 일부 구간만 검사됨 (검사 1/2 구간)'), findsOneWidget);
      if (screen is DetailScreen) {
        expect(find.text('입과 소리가 맞는 지점을 찾지 못했어요'), findsOneWidget);
      }
    }
  });
  for (final code in ['media_unreadable', 'gate_error', 'gate_timeout']) {
    testWidgets('$code는 접근 불가가 아닌 분석하지 못함으로 안내한다', (tester) async {
      final json = mockResultJson(MockScenario.unavailable, 'gate-failed');
      json['reason_code'] = code;
      json['abstention_reason'] = 'insufficient_evidence';
      json['explanations'] = <dynamic>[];
      final res = AnalysisResult.fromJson(json);
      await pumpScreen(tester, ResultScreen(
        kind: resolveScreen(res, allowVerdictLabels: false), result: res,
        onShowDetail: noop, onRestart: noop,
      ));
      expect(find.text('분석하지 못함'), findsOneWidget);
      expect(find.text('영상 접근 불가'), findsNothing);
      expect(find.textContaining('영상을 보지 않았으므로'), findsNothing);
      expect(find.textContaining('TRINITY는 분석이 허가된 영상만'), findsNothing);
      expect(find.text(reasonText(code)!), findsOneWidget);
      expect(find.textContaining(ResultScreen.noJudgement), findsOneWidget);
    });
  }
  for (final status in ['unsupported', 'insufficient_quality']) {
    testWidgets('$status의 abstained 판정 상태를 보류로 표시한다', (tester) async {
      final json = mockResultJson(MockScenario.outOfScope, 'gate-rejected');
      json['analysis_status'] = status;
      json['verdict_status'] = 'abstained';
      final res = AnalysisResult.fromJson(json);
      await pumpScreen(tester, ResultScreen(
        kind: resolveScreen(res, allowVerdictLabels: false), result: res,
        onShowDetail: noop, onRestart: noop,
      ));
      expect(find.text('보류', skipOffstage: false), findsOneWidget);
      expect(find.text('적용 대상 아님', skipOffstage: false), findsNothing);
    });
  }
  group('모든 화면', () {
    screens().forEach((name, bare) {
      // 실제 앱처럼 상단 메뉴(영상 확인 / 이용 안내)가 있는 상태로 본다
      final screen = TrinityNav(onHome: noop, onGuide: noop, child: bare);
      for (final size in [phone, desktop]) {
        testWidgets('$name ${size.width.toInt()}: 맨 위에 고지 띠가 있다', (tester) async {
          await pumpScreen(tester, screen, size: size);
          expect(find.text(band), findsOneWidget);
          expect(tester.getTopLeft(find.byType(NoticeBand)).dy, 0);
          expect(tester.takeException(), isNull);
        });
      }

      for (final scale in [1.3, 2.0]) {
        testWidgets('$name: 글자 크기 $scale배, 360×640에서 넘치지 않는다', (tester) async {
          await pumpScreen(tester, screen, scale: scale);
          expect(tester.takeException(), isNull);
          await scrollToEnd(tester);
          expect(tester.takeException(), isNull);
        });
      }

      testWidgets('$name: 320, 768, 769, 1280 너비와 어두운 테마에서 넘치지 않는다', (tester) async {
        await pumpScreen(tester, screen, scale: 2.0, size: const Size(320, 568));
        expect(tester.takeException(), isNull);
        for (final width in [768.0, 769.0, 1280.0]) {
          for (final scale in [1.0, 2.0]) {
            await pumpScreen(tester, screen, scale: scale, size: Size(width, 800));
            expect(tester.takeException(), isNull, reason: '$width × $scale');
          }
        }
        await pumpScreen(tester, screen, brightness: Brightness.dark);
        expect(tester.takeException(), isNull);
      });

      testWidgets('$name: 초록 계열 글자가 없다', (tester) async {
        await pumpScreen(tester, screen);
        for (final t in tester.widgetList<Text>(find.byType(Text, skipOffstage: false))) {
          final c = t.style?.color;
          // 본문·보조색의 옅은 초록빛 회색(채도 낮음)은 허용하고, 뚜렷한 초록만 막는다
          if (c != null) expect(c.g - (c.r > c.b ? c.r : c.b) > 0.06, isFalse, reason: '초록 계열 글자: ${t.data}');
        }
      });
    });
  });

  for (final size in [phone, desktop]) {
    testWidgets('홈 ${size.width}: 하나의 링크 입력과 두 동작, 신호별 설명', (tester) async {
      await pumpScreen(tester, InputScreen(onSubmit: (_) {}), size: size);
      expect(find.text(InputScreen.tagline), findsOneWidget);
      expect(find.byType(TextField), findsOneWidget);
      expect(find.text('붙여넣기'), findsOneWidget);
      expect(find.text('살펴보기'), findsOneWidget);
      for (final title in ['화면 가운데의 무늬', '움직임', '입과 소리']) {
        expect(find.text(title), findsOneWidget);
      }
    });
  }

  group('홈: 입력', () {
    for (final size in [phone, desktop]) {
      testWidgets('${size.width.toInt()}: 주소를 넘기고 빈 입력은 막는다. 파일 고르기는 없다', (tester) async {
        final sent = <String>[];
        await pumpScreen(tester, InputScreen(onSubmit: sent.add), size: size);
        await tester.ensureVisible(find.text(InputScreen.submitLabel));
        await tester.tap(find.text(InputScreen.submitLabel));
        await tester.pump();
        expect(sent, isEmpty);
        expect(find.text('YouTube 영상 주소를 넣어 주세요.'), findsOneWidget);
        await tester.enterText(find.byType(TextField), '  https://youtu.be/abc  ');
        await tester.ensureVisible(find.text(InputScreen.submitLabel));
        await tester.tap(find.text(InputScreen.submitLabel));
        expect(sent, ['https://youtu.be/abc']);
        expect(find.textContaining('파일 선택', skipOffstage: false), findsNothing);
        expect(find.textContaining('업로드하', skipOffstage: false), findsNothing);
      });
    }

    testWidgets('앱 배치: mock에서만 예시 버튼과 가상 결과 고르기가 보인다', (tester) async {
      MockScenario? picked;
      final sent = <String>[];
      await pumpScreen(tester, InputScreen(onSubmit: sent.add));
      expect(find.text(InputScreen.exampleLabel, skipOffstage: false), findsNothing);
      expect(find.text('가상 결과 고르기', skipOffstage: false), findsNothing);
      await pumpScreen(
        tester,
        InputScreen(onSubmit: sent.add, mockScenario: MockScenario.abstained, onMockScenarioChanged: (s) => picked = s),
      );
      await tester.ensureVisible(find.text('가상 결과 고르기', skipOffstage: false));
      await tester.pump();
      await tester.tap(find.text('가상 결과 고르기'));
      await tester.pump();
      await tester.ensureVisible(find.text('의심 신호 발견', skipOffstage: false));
      await tester.pump();
      await tester.tap(find.text('의심 신호 발견'));
      expect(picked, MockScenario.suspicious);
      await tester.ensureVisible(find.text(InputScreen.exampleLabel, skipOffstage: false));
      await tester.pump();
      await tester.tap(find.text(InputScreen.exampleLabel));
      expect(sent, [InputScreen.exampleUrl]);
    });

    testWidgets('요청 중에는 버튼이 꺼진다', (tester) async {
      final sent = <String>[];
      await pumpScreen(tester, InputScreen(onSubmit: sent.add, busy: true));
      await tester.ensureVisible(find.text('요청하는 중…'));
      await tester.tap(find.text('요청하는 중…'));
      expect(sent, isEmpty);
    });
  });

  group('분석 중', () {
    testWidgets('단계 이름과 상태만 보이고 숫자 %는 없다', (tester) async {
      await pumpScreen(
        tester,
        ProgressScreen(
          state: const JobState(jobStatus: JobStatus.processing, stage: 'waverep', completedStages: ['validating', 'access_check', 'preprocessing']),
          onRestart: noop,
        ),
      );
      expect(colorOfText(tester, '분석 중'), light.muted);
      for (final label in ['말하는 구간 찾기', '화면 가운데 무늬 살펴보기', '움직임', '입과 소리']) {
        expect(find.text(label, skipOffstage: false), findsOneWidget);
      }
      expect(find.text('끝남', skipOffstage: false), findsOneWidget);
      expect(find.text('진행 중', skipOffstage: false), findsOneWidget);
      expect(find.text('대기', skipOffstage: false), findsNWidgets(2));
      for (final text in allText(tester)) {
        expect(text.contains('%'), isFalse, reason: text);
        expect(RegExp(r'\d').hasMatch(text), isFalse, reason: text);
      }
      expect(find.byType(LinearProgressIndicator, skipOffstage: false), findsNothing);
      expect(find.byType(CircularProgressIndicator, skipOffstage: false), findsNothing);
      expect(find.text('처음으로', skipOffstage: false), findsNothing);
    });

    testWidgets('조기 종료되어 모델을 실행하지 않은 단계는 건너뜀이다', (tester) async {
      await pumpScreen(tester, ProgressScreen(state: const JobState(
        jobStatus: JobStatus.processing, stage: 'finalizing',
        completedStages: ['validating', 'access_check', 'preprocessing'],
      ), onRestart: noop), size: desktop);
      expect(find.text('건너뜀', skipOffstage: false), findsNWidgets(3));
      expect(find.text('끝남', skipOffstage: false), findsOneWidget);
    });

    testWidgets('대기 중에는 네 단계 모두 대기다', (tester) async {
      await pumpScreen(tester, ProgressScreen(state: const JobState(jobStatus: JobStatus.queued), onRestart: noop));
      expect(find.text('대기 중'), findsOneWidget);
      expect(find.text('대기', skipOffstage: false), findsNWidgets(4));
    });
    testWidgets('작업 실패는 판정이 아니라고 알린다', (tester) async {
      var restarted = false;
      await pumpScreen(
        tester,
        ProgressScreen(
          state: const JobState(jobStatus: JobStatus.failed, completedStages: ['validating']),
          failureReasonCode: 'timeout',
          onRestart: () => restarted = true,
        ),
      );
      expect(colorOfText(tester, '분석 실패'), light.warning);
      expect(find.text(ProgressScreen.notVerdict), findsOneWidget);
      expect(find.text(reasonText('timeout')!), findsOneWidget);
      expect(find.text('의심 신호 낮음', skipOffstage: false), findsNothing);
      await tester.ensureVisible(find.text('처음으로', skipOffstage: false));
      await tester.pump();
      await tester.tap(find.text('처음으로'));
      expect(restarted, isTrue);
    });
  });

  group('결과 요약', () {
    final expected = {
      ScreenKind.suspicious: (MockScenario.suspicious, '의심 신호 발견', StatusTone.suspicious),
      ScreenKind.low: (MockScenario.low, '의심 신호 낮음', StatusTone.low),
      ScreenKind.abstained: (MockScenario.abstained, '판단 보류', StatusTone.warning),
      ScreenKind.unavailable: (MockScenario.unavailable, '영상 접근 불가', StatusTone.warning),
      ScreenKind.outOfScope: (MockScenario.outOfScope, '분석 대상 아님', StatusTone.muted),
    };
    expected.forEach((kind, e) {
      final (scenario, label, tone) = e;
      for (final p in TPalette.all) {
        testWidgets('$label (${p.brightness.name}): 라벨과 색', (tester) async {
          await pumpScreen(tester, result(kind, scenario), brightness: p.brightness);
          expect(find.text(label), findsOneWidget);
          expect(colorOfText(tester, label), tone.fg(p));
          for (final other in expected.values.map((v) => v.$2).where((l) => l != label)) {
            expect(find.text(other, skipOffstage: false), findsNothing);
          }
        });
      }

      testWidgets('$label: 숫자 점수와 퍼센트가 없다', (tester) async {
        await pumpScreen(tester, result(kind, scenario));
        for (final text in allText(tester)) {
          expect(text.contains('%'), isFalse, reason: text);
          expect(RegExp(r'\d[.,]\d').hasMatch(text), isFalse, reason: '소수 점수로 보이는 글자: $text');
          expect(text.contains('확률'), isFalse, reason: text);
          expect(text.contains('점수'), isFalse, reason: text);
        }
      });

      testWidgets('$label: 작업·분석·판정을 따로 보여 준다', (tester) async {
        await pumpScreen(tester, result(kind, scenario));
        expect(find.text('이번 요청의 상태', skipOffstage: false), findsOneWidget);
        expect(find.text('종료', skipOffstage: false), findsOneWidget);
        expect(find.text(verdictText(kind), skipOffstage: false), findsOneWidget);
        expect(find.text(analysisStatusLabel[mockResult(scenario).analysisStatus]!, skipOffstage: false), findsOneWidget);
        expect(find.text(ResultScreen.summaryNote, skipOffstage: false), findsOneWidget);
      });
    });

    testWidgets('발견: 조작을 확정하지 않는다고 적는다', (tester) async {
      await pumpScreen(tester, result(ScreenKind.suspicious, MockScenario.suspicious));
      expect(find.text(ResultScreen.suspiciousDisclaimer), findsOneWidget);
    });

    testWidgets('낮음: 무채색 라벨, 진짜라는 뜻이 아니라는 문구, "안전"·"진짜 영상입니다" 없음', (tester) async {
      for (final p in TPalette.all) {
        await pumpScreen(tester, result(ScreenKind.low, MockScenario.low), brightness: p.brightness);
        expect(colorOfText(tester, '의심 신호 낮음'), p.low);
        final chip = tester.widget<Container>(
            find.ancestor(of: find.text('의심 신호 낮음'), matching: find.byType(Container)).first);
        expect((chip.decoration as BoxDecoration).color, p.lowBg);
      }
      expect(find.text(ResultScreen.lowDisclaimer), findsOneWidget);
      for (final text in allText(tester)) {
        expect(text.contains('안전'), isFalse, reason: text);
        expect(text.contains('진짜 영상입니다'), isFalse, reason: text);
      }
    });

    testWidgets('보류: 이유를 적고 어느 쪽으로도 판단하지 않았다고 적는다', (tester) async {
      await pumpScreen(tester, result(ScreenKind.abstained, MockScenario.abstained));
      expect(find.text('판단을 보류한 이유'), findsOneWidget);
      expect(find.text(reasonText('no_valid_fusion_model')!), findsOneWidget);
      expect(find.text(ResultScreen.noJudgement), findsOneWidget);
    });

    testWidgets('분석 구간, 신호별 확인 내용, 비교 기준의 준비 상태를 보여 준다', (tester) async {
      await pumpScreen(tester, result(ScreenKind.abstained, MockScenario.abstained));
      for (final title in ['분석한 구간', '신호별 확인 내용', '진짜 영상 범위와 비교', '비교 기준 준비 중 → 판단 보류', '참고 정보, 진위 단정 아님']) {
        expect(find.text(title, skipOffstage: false), findsOneWidget);
      }
    });

    testWidgets('발견·낮음·보류는 분석 범위를 보여 준다', (tester) async {
      for (final (kind, s) in [
        (ScreenKind.suspicious, MockScenario.suspicious),
        (ScreenKind.low, MockScenario.low),
        (ScreenKind.abstained, MockScenario.abstained),
      ]) {
        await pumpScreen(tester, result(kind, s));
        expect(find.text(CoverageBar.title, skipOffstage: false), findsOneWidget);
        expect(find.text(CoverageBar.disclaimer, skipOffstage: false), findsOneWidget);
        expect(find.text('영상 1분 0초 가운데 20초를 분석했습니다.', skipOffstage: false), findsOneWidget);
      }
    });

    testWidgets('접근 불가: 이유를 적고 판정하지 않으며 분석 범위를 그리지 않는다', (tester) async {
      await pumpScreen(tester, result(ScreenKind.unavailable, MockScenario.unavailable));
      expect(find.text(reasonText('access_not_authorized')!), findsOneWidget);
      expect(find.textContaining(ResultScreen.noJudgement), findsOneWidget);
      expect(find.byType(CoverageBar, skipOffstage: false), findsNothing);
    });

    testWidgets('대상 아님: 이유를 적고 판정하지 않는다', (tester) async {
      await pumpScreen(tester, result(ScreenKind.outOfScope, MockScenario.outOfScope));
      expect(find.textContaining(analysisStatusText[AnalysisStatus.outOfScope]!), findsOneWidget);
      expect(find.text(ResultScreen.noJudgement), findsOneWidget);
      expect(find.byType(CoverageBar, skipOffstage: false), findsNothing);
    });

    testWidgets('넓은 화면에서는 요청 상태가 오른쪽에 놓인다', (tester) async {
      await pumpScreen(tester, result(ScreenKind.abstained, MockScenario.abstained), size: desktop);
      expect(tester.getTopLeft(find.text('이번 요청의 상태')).dx,
          greaterThan(tester.getTopLeft(find.text('판단 보류')).dx + 300));
    });

    testWidgets('버튼이 동작한다', (tester) async {
      final calls = <String>[];
      await pumpScreen(tester, ResultScreen(
        kind: ScreenKind.abstained, result: mockResult(MockScenario.abstained),
        onShowDetail: () => calls.add('detail'), onRestart: () => calls.add('restart'),
      ));
      await tester.tap(find.text('새 영상 확인'));
      for (final label in ['판단 근거 살펴보기', '다른 영상 확인']) {
        await tester.ensureVisible(find.text(label, skipOffstage: false));
        await tester.pump();
        await tester.tap(find.text(label));
      }
      expect(calls, ['restart', 'detail', 'restart']);
    });
  });

  group('판단 근거 상세', () {
    testWidgets('세 신호의 근거와 상태를 보여 주고 원시 점수는 숨긴다', (tester) async {
      await pumpScreen(tester, DetailScreen(result: mockResult(MockScenario.abstained), onBack: noop));
      for (final text in ['0.81', '4.20', '0.00', '원시 점수', 'LSE-C', 'LSE-D']) {
        expect(find.textContaining(text, skipOffstage: false), findsNothing);
      }
      expect(find.textContaining('움직임이 부족합니다.', skipOffstage: false), findsOneWidget);
      expect(find.textContaining(DetailScreen.syncNote, skipOffstage: false), findsOneWidget);
    });

    testWidgets('서버가 보낸 세 상태를 그대로 보여 준다', (tester) async {
      await pumpScreen(tester, DetailScreen(result: mockResult(MockScenario.abstained), onBack: noop));
      for (final wire in ['finished', 'partial', 'abstained', 'no_valid_fusion_model']) {
        expect(find.text(wire, skipOffstage: false), findsOneWidget);
      }
    });

    testWidgets('접근 불가 결과의 상세는 모든 지표가 "값 없음"이다', (tester) async {
      await pumpScreen(tester, DetailScreen(result: mockResult(MockScenario.unavailable), onBack: noop));
      expect(find.text('실제로 측정한 길이를 확인할 수 없습니다.', skipOffstage: false), findsOneWidget);
    });
  });

  group('이용 안내', () {
    testWidgets('네 가지 안내와 시작 버튼', (tester) async {
      var started = false;
      await pumpScreen(tester, GuideScreen(onStart: () => started = true));
      for (final (title, body) in GuideScreen.items) {
        expect(find.text(title, skipOffstage: false), findsOneWidget);
        expect(find.text(body, skipOffstage: false), findsOneWidget);
      }
      expect(find.textContaining('진짜 영상이라는 뜻은 아닙니다', skipOffstage: false), findsOneWidget);
      expect(find.textContaining('영상 파일 업로드는 받지 않습니다', skipOffstage: false), findsOneWidget);
      await tester.ensureVisible(find.text('영상 확인하러 가기', skipOffstage: false));
      await tester.pump();
      await tester.tap(find.text('영상 확인하러 가기'));
      expect(started, isTrue);
    });
  });
}
