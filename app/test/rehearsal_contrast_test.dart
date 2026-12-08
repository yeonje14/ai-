import 'dart:convert';
import 'dart:io';
import 'dart:math' as math;
import 'dart:ui' as ui;

import 'package:flutter/material.dart';
import 'package:flutter/rendering.dart';
import 'package:flutter/services.dart';
import 'package:trinity_app/design/widgets.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:trinity_app/api/mock_api.dart';
import 'package:trinity_app/api/models.dart';
import 'package:trinity_app/design/theme.dart';
import 'package:trinity_app/design/tokens.dart';
import 'package:trinity_app/screens/input_screen.dart';
import 'package:trinity_app/screens/detail_screen.dart';
import 'package:trinity_app/screens/result_screen.dart';
import 'package:trinity_app/view_state.dart';

const _body = '화면 가운데의 무늬를 살펴봤어요.';

AnalysisResult _result() {
  final directory = Platform.environment['TRINITY_REHEARSAL_DIRECTORY'];
  if (directory != null && File('$directory/a.json').existsSync()) {
    final recording = jsonDecode(File('$directory/a.json').readAsStringSync());
    return AnalysisResult.fromJson(recording['result']);
  }
  final json = mockResultJson(MockScenario.abstained, 'contrast');
  return AnalysisResult.fromJson(json);
}

class _Raster {
  _Raster(this.bytes, this.width);
  final Uint8List bytes;
  final int width;

  Color pixel(int x, int y) {
    final i = (y * width + x) * 4;
    return Color.fromARGB(255, bytes[i], bytes[i + 1], bytes[i + 2]);
  }
}

Future<_Raster> _raster(WidgetTester tester, GlobalKey key) async {
  final boundary =
      key.currentContext!.findRenderObject() as RenderRepaintBoundary;
  return (await tester.runAsync(() async {
    final image = await boundary.toImage();
    try {
      final data = await image.toByteData(format: ui.ImageByteFormat.rawRgba);
      return _Raster(data!.buffer.asUint8List(), image.width);
    } finally {
      image.dispose();
    }
  }))!;
}

Future<GlobalKey> _show(WidgetTester tester, Size size, Widget home) async {
  tester.view.devicePixelRatio = 1;
  tester.view.physicalSize = size;
  addTearDown(tester.view.reset);
  final key = GlobalKey();
  await tester.pumpWidget(
    RepaintBoundary(
      key: key,
      child: MaterialApp(theme: buildTrinityTheme(), home: home),
    ),
  );
  await tester.pumpAndSettle();
  return key;
}

// 글자를 숨긴 같은 프레임에서 글자 영역의 모든 배경 픽셀을 검사한다.
// 획의 안티앨리어싱이나 특정 글꼴의 별빛 가림 여부에 의존하지 않는다.
Future<double> _textContrast(
  WidgetTester tester,
  GlobalKey key,
  String label,
) async {
  final finder = find.text(label).first;
  await tester.ensureVisible(finder);
  await tester.pumpAndSettle();
  final paragraph = tester.renderObject<RenderParagraph>(finder);
  final original = paragraph.text as TextSpan;
  final style = original.style!;
  final rect = tester.getRect(finder);
  paragraph.text = TextSpan(
    text: original.text,
    style: style.copyWith(color: Colors.transparent),
  );
  try {
    await tester.pump();
    final raster = await _raster(tester, key);
    var worst = double.infinity;
    for (var y = rect.top.ceil(); y < rect.bottom.floor(); y++) {
      for (var x = rect.left.ceil(); x < rect.right.floor(); x++) {
        worst = math.min(
          worst,
          contrastRatio(style.color!, raster.pixel(x, y)),
        );
      }
    }
    expect(worst.isFinite, isTrue);
    return worst;
  } finally {
    paragraph.text = original;
    await tester.pump();
  }
}

// 입력란 위쪽 직선에서 실제 선 픽셀을 찾아 양쪽 인접 면을 비교한다.
Future<(double, double)> _topEdge(
  WidgetTester tester,
  GlobalKey key,
  Color line,
) async {
  final rect = tester.getRect(find.byType(TextField));
  final raster = await _raster(tester, key);
  var outside = double.infinity;
  var inside = double.infinity;
  for (var y = rect.top.floor() - 1; y <= rect.top.ceil() + 2; y++) {
    for (var x = rect.left.ceil() + 32; x < rect.right.floor() - 32; x++) {
      if (raster.pixel(x, y) != line) continue;
      outside = math.min(outside, contrastRatio(line, raster.pixel(x, y - 2)));
      inside = math.min(inside, contrastRatio(line, raster.pixel(x, y + 2)));
    }
  }
  expect(outside.isFinite && inside.isFinite, isTrue, reason: '실제 테두리 픽셀 필요');
  return (outside, inside);
}

void main() {
  for (final size in [const Size(1100, 900), const Size(390, 844)]) {
    testWidgets('요약 본문과 판단 보류 라벨의 합성 배경 대비 $size', (tester) async {
      final key = await _show(
        tester,
        size,
        ResultScreen(
          kind: ScreenKind.abstained,
          result: _result(),
          onShowDetail: () {},
          onRestart: () {},
        ),
      );
      final label = await _textContrast(tester, key, '판단 보류');
      final body = await _textContrast(tester, key, _body);
      debugPrint('요약 $size 본문 $body 라벨 $label');
      expect(label, greaterThanOrEqualTo(4.5));
      expect(body, greaterThanOrEqualTo(4.5));
    });
    testWidgets('입력 안내와 상세 하단의 합성 배경 대비 $size', (tester) async {
      final input = await _show(tester, size, InputScreen(onSubmit: (_) {}));
      final intro = await _textContrast(tester, input, '입술의 움직임과 목소리가 같은 시점에 나타나는지 살펴봅니다.');
      final details = await _show(tester, size, DetailScreen(result: _result(), onBack: () {}));
      final note = await _textContrast(tester, details, '작업이 끝난 것, 분석이 된 것, 판정을 낸 것은 서로 달라요.');
      debugPrint('안내 $size 입력 $intro 상세 $note');
      expect(intro, greaterThanOrEqualTo(4.5));
      expect(note, greaterThanOrEqualTo(4.5));
    });
    testWidgets('주 버튼 그라데이션과 키보드 포커스 선의 합성 대비 $size', (tester) async {
      final key = await _show(tester, size, InputScreen(onSubmit: (_) {}));
      final button = find.byType(PrimaryButton);
      final label = find.text(InputScreen.submitLabel);
      final text = await _textContrast(tester, key, InputScreen.submitLabel);
      for (var i = 0; i < 12 && !Focus.of(tester.element(label)).hasPrimaryFocus; i++) {
        await tester.sendKeyEvent(LogicalKeyboardKey.tab);
        await tester.pumpAndSettle();
      }
      expect(Focus.of(tester.element(label)).hasPrimaryFocus, isTrue);
      await tester.ensureVisible(button);
      await tester.pumpAndSettle();
      final raster = await _raster(tester, key);
      final rect = tester.getRect(button);
      final line = TPalette.dark.ink;
      var minimum = double.infinity;
      for (var x = rect.left.ceil() + 32; x < rect.right.floor() - 32; x++) {
        final y = rect.top.ceil() + 1;
        if (raster.pixel(x, y) == line) {
          for (final dy in [-5, 5]) {
            minimum = math.min(minimum, contrastRatio(line, raster.pixel(x, y + dy)));
          }
        }
      }
      debugPrint('버튼 $size 글자 $text 포커스 $minimum');
      expect(minimum.isFinite, isTrue);
      expect(minimum, greaterThanOrEqualTo(3));
      expect(text, greaterThanOrEqualTo(4.5));
    });
    testWidgets('주소 입력란 기본·포커스의 렌더링 테두리 대비 $size', (tester) async {
      final key = await _show(tester, size, InputScreen(onSubmit: (_) {}));
      final normal = await _topEdge(tester, key, TPalette.dark.controlLine);
      await tester.tap(find.byType(TextField));
      await tester.pumpAndSettle();
      final focused = await _topEdge(tester, key, TPalette.dark.accent);
      debugPrint('주소 $size 기본 $normal 포커스 $focused (바깥, 안쪽)');
      for (final edge in [normal, focused]) {
        expect(math.min(edge.$1, edge.$2), greaterThanOrEqualTo(3));
      }
    });
  }
}
