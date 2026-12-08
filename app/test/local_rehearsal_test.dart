// 비공개 실측 녹화로 앱의 목록 → 재생 → 결과 → 상세를 확인한다.
import 'dart:convert';
import 'dart:io';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:trinity_app/api/models.dart';
import 'package:trinity_app/api/replay_api.dart';
import 'package:trinity_app/app.dart';
import 'package:trinity_app/config.dart';
import 'package:trinity_app/screens/detail_screen.dart';
import 'package:trinity_app/screens/result_screen.dart';
import 'package:trinity_app/view_state.dart';

void main() {
  final directory = Platform.environment['TRINITY_REHEARSAL_DIRECTORY'];
  testWidgets('로컬 실측 녹화를 앱에서 끝까지 재생한다', (tester) async {
    String read(String name) => File('$directory/$name').readAsStringSync();
    final names = (jsonDecode(read('index.json')) as List).cast<String>();
    expect(names, isNotEmpty);
    expect(names, everyElement(isIn(const ['a.json', 'b.json', 'e.json'])));
    for (final name in names) {
      final data = jsonDecode(read(name)) as Map<String, dynamic>;
      final expected = AnalysisResult.fromJson(data['result'] as Map<String, dynamic>);
      expect(expected.mediaProvenance, 'registered_authorized_source');
      expect(data['result']['gate_bypassed'], isFalse);
      var elapsed = Duration.zero;
      final api = ReplayApi(
        loadAsset: (path) async => read(path.split('/').last),
        now: () => elapsed,
      );
      await tester.pumpWidget(TrinityApp(config: const AppConfig(mode: ApiMode.replay), api: api));
      await tester.pump();
      await tester.tap(find.text(data['label'] as String));
      await tester.pump();
      for (final row in data['status_sequence'] as List) {
        final at = Duration(microseconds: ((row['after_sec'] as num) * 1000000).round());
        final step = at - elapsed;
        elapsed = at;
        await tester.pump(step);
        await tester.pump();
      }
      final summary = tester.widget<ResultScreen>(find.byType(ResultScreen));
      expect(summary.result.raw, expected.raw);
      expect(find.text('시연용 녹화 결과'), findsOneWidget);
      expect(find.text(coverageCaption(expected.coverage)), findsOneWidget);
      final reason = reasonText(expected.reasonCode ?? expected.abstentionReason);
      if (reason != null) expect(find.textContaining(reason), findsWidgets);
      for (final e in expected.explanations.where((e) => e.templateId == 'ANALYSIS_WINDOW')) {
        expect(find.text(windowEvidenceText(e)), findsOneWidget);
      }
      final detail = find.text('판단 근거 살펴보기');
      await tester.ensureVisible(detail);
      await tester.tap(detail);
      await tester.pump();
      expect(tester.widget<DetailScreen>(find.byType(DetailScreen)).result.raw, expected.raw);
      expect(find.text(coverageCaption(expected.coverage)), findsOneWidget);
      for (final axis in expected.axes.values) {
        expect(find.text('확인 상태 · ${axisStatusLabel(axis)}'), findsWidgets);
      }
      final windows = expected.coverage?.segments ?? [];
      if (windows.isNotEmpty) {
        final chip = find.byType(ChoiceChip).last;
        await tester.ensureVisible(chip);
        await tester.tap(chip);
        await tester.pumpAndSettle();
        expect(tester.widget<ChoiceChip>(chip).selected, isTrue);
        expect(find.text('선택한 측정 구간의 길이'), findsOneWidget);
      }
      await tester.pumpWidget(const SizedBox.shrink());
    }
  }, skip: directory == null);
}
