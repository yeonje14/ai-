import 'dart:async';

import 'package:flutter/material.dart';

import 'api/analysis_api.dart';
import 'api/mock_api.dart';
import 'api/models.dart';
import 'api/replay_api.dart';
import 'config.dart';
import 'design/theme.dart';
import 'design/tokens.dart';
import 'design/widgets.dart';
import 'screens/detail_screen.dart';
import 'screens/guide_screen.dart';
import 'screens/input_screen.dart';
import 'screens/progress_screen.dart';
import 'screens/result_screen.dart';
import 'screens/session_screen.dart';
import 'view_state.dart';

class TrinityApp extends StatelessWidget {
  const TrinityApp({super.key, required this.config, required this.api});

  final AppConfig config;
  final AnalysisApi api;

  @override
  Widget build(BuildContext context) {
    return MaterialApp(
      title: 'TRINITY',
      debugShowCheckedModeBanner: false,
      theme: buildTrinityTheme(),
      builder: (context, child) => MotionPreferences(child: child!),
      home: config.mode == ApiMode.server && api is HttpAnalysisApi
          ? SessionScreen(api: api as HttpAnalysisApi, flow: (id, back) =>
              AnalysisFlow(config: config, api: api, initialId: id, onJobs: back))
          : AnalysisFlow(config: config, api: api),
    );
  }
}

enum _Phase { input, progress, result, detail }

// 이용 안내는 어느 단계에서든 열 수 있고, 닫으면 보던 화면으로 돌아간다.

/// 입력 → 분석 중(상태 조회 반복) → 결과 → 상세.
class AnalysisFlow extends StatefulWidget {
  const AnalysisFlow({super.key, required this.config, required this.api, this.initialId, this.onJobs});

  final String? initialId;
  final VoidCallback? onJobs;

  final AppConfig config;
  final AnalysisApi api;

  @override
  State<AnalysisFlow> createState() => _AnalysisFlowState();
}

class _AnalysisFlowState extends State<AnalysisFlow> {
  _Phase _phase = _Phase.input;
  bool _busy = false;
  String? _inputError;
  String? _analysisId;
  JobState _job = const JobState(jobStatus: JobStatus.queued);
  String? _pollWarning;
  AnalysisResult? _result;
  Timer? _timer;
  bool _polling = false;
  bool _guide = false;
  bool _cancelRequested = false;
  String? _cancelError;

  ReplayApi? get _replay => widget.api is ReplayApi ? widget.api as ReplayApi : null;
  late final _recordings = _replay?.recordings();

  MockAnalysisApi? get _mock => widget.api is MockAnalysisApi ? widget.api as MockAnalysisApi : null;

  @override
  void initState() {
    super.initState();
    if (widget.initialId != null) {
      _phase = _Phase.progress;
      _analysisId = widget.initialId;
      _timer = Timer.periodic(widget.config.pollInterval, (_) => _poll());
      _poll();
    }
  }

  @override
  void dispose() {
    _timer?.cancel();
    super.dispose();
  }

  Future<void> _submit(String url) async {
    if (_busy) return;
    setState(() {
      _busy = true;
      _inputError = null;
    });
    try {
      final created = await widget.api.create(url);
      if (!mounted) return;
      setState(() {
        _busy = false;
        _analysisId = created.analysisId;
        _job = JobState(jobStatus: created.jobStatus);
        _pollWarning = null;
        _result = null;
        _phase = _Phase.progress;
        _cancelRequested = false;
        _cancelError = null;
      });
      _timer?.cancel();
      if (_replay != null) {
        await _poll();
      } else {
        _timer = Timer.periodic(widget.config.pollInterval, (_) => _poll());
      }
    } on ApiException catch (e) {
      if (!mounted) return;
      setState(() {
        _busy = false;
        _inputError = e.kind == ApiErrorKind.network && widget.api is HttpAnalysisApi
            ? '접수 여부를 확인하지 못했습니다. 같은 주소로 다시 요청하면 기존 접수를 확인합니다.'
            : apiErrorText(e);
      });
    }
  }

  Future<void> _poll() async {
    final id = _analysisId;
    if (_polling || id == null) return;
    _polling = true;
    try {
      final job = await widget.api.status(id);
      if (!mounted || id != _analysisId) return;
      if (job.isActive) {
        setState(() {
          _job = job;
          _pollWarning = null;
        });
        final replay = _replay;
        if (replay != null) _timer = Timer(replay.untilNextState, _poll);
        return;
      }
      // 작업이 끝났다(finished·failed·cancelled). 결과를 받아 화면을 정한다.
      final res = await widget.api.result(id);
      if (!mounted || id != _analysisId) return;
      final result = res.result;
      if (result == null) {
        setState(() => _job = res.pending ?? job); // 아직 202면 다음 주기에 다시 본다
        return;
      }
      _timer?.cancel();
      setState(() {
        _job = job;
        _pollWarning = null;
        _result = result;
        _phase = result.jobStatus == JobStatus.finished ? _Phase.result : _Phase.progress;
      });
    } on ApiException catch (e) {
      if (!mounted || id != _analysisId) return;
      if (e.retryAt != null) return; // API는 기한까지 실제 HTTP 요청을 보내지 않는다.
      if (e.kind == ApiErrorKind.network || e.kind == ApiErrorKind.server) {
        setState(() => _pollWarning = e.statusCode == 503 && e.reasonCode == 'temporarily_unavailable'
            ? '서버가 사용 중입니다'
            : '연결이 끊겼어요'); // 다음 주기에 다시 조회한다
      } else {
        _timer?.cancel();
        setState(() {
          _phase = _Phase.input;
          _inputError = apiErrorText(e);
        });
      }
    } finally {
      _polling = false;
    }
  }

  Future<void> _cancel() async {
    final id = _analysisId;
    if (id == null || !_job.isActive || _cancelRequested) return;
    setState(() {
      _cancelRequested = true;
      _cancelError = null;
    });
    try {
      await widget.api.cancel(id);
      if (!mounted || id != _analysisId) return;
      // 202/412 모두 실제 상태로 화면을 정한다. DELETE를 다시 호출하지 않는다.
      await _poll();
    } on ApiException catch (e) {
      if (!mounted || id != _analysisId) return;
      setState(() {
        _cancelRequested = false;
        _cancelError = apiErrorText(e);
      });
    }
  }

  void _restart() {
    _timer?.cancel();
    if (widget.onJobs != null) {
      widget.onJobs!();
      return;
    }
    setState(() {
      _phase = _Phase.input;
      _analysisId = null;
      _result = null;
      _inputError = null;
      _busy = false;
      _guide = false;
      _cancelRequested = false;
      _cancelError = null;
    });
  }

  /// 상단의 "영상 확인"·로고: 이용 안내를 닫는다. 진행 중인 분석이 없으면 처음으로 간다.
  void _goHome() {
    if (_guide) {
      setState(() => _guide = false);
      return;
    }
    if (_phase != _Phase.progress || !_job.isActive) _restart();
  }

  @override
  Widget build(BuildContext context) {
    return TrinityNav(
      onHome: _goHome,
      onGuide: () => setState(() => _guide = true),
      inGuide: _guide,
      serverMode: widget.config.mode == ApiMode.server,
      replayMode: widget.config.mode == ApiMode.replay,
      child: _guide ? GuideScreen(onStart: () => setState(() => _guide = false)) : _screen(context),
    );
  }

  Widget _screen(BuildContext context) {
    final result = _result;
    switch (_phase) {
      case _Phase.input:
        if (_replay != null) {
          return TrinityScaffold(children: [
            Semantics(header: true, child: Text('시연용 녹화 결과 보기', style: TText.display.copyWith(color: context.palette.ink))),
            const SizedBox(height: TSpace.x2),
            Text('앞서 실행한 검사 기록을 다시 봅니다.', style: TText.body.copyWith(color: context.palette.muted)),
            const SectionTitle('녹화 선택'),
            FutureBuilder<List<RecordingEntry>>(
              future: _recordings,
              builder: (context, snapshot) {
                if (snapshot.hasError) return const InfoBox(body: '녹화 목록을 불러올 수 없습니다.', tone: StatusTone.warning);
                if (!snapshot.hasData) return const Text('녹화 목록을 불러오는 중입니다.');
                if (snapshot.data!.isEmpty) return const InfoBox(body: '아직 등록된 녹화가 없습니다.');
                return Column(crossAxisAlignment: CrossAxisAlignment.stretch, children: [
                  for (final item in snapshot.data!)
                    Padding(
                      padding: const EdgeInsets.only(top: 16),
                      child: Panel(child: PrimaryButton(label: item.label, icon: Icons.play_arrow_rounded,
                          onPressed: _busy ? null : () => _submit(item.filename))),
                    ),
                  if (_inputError != null) Text(_inputError!),
                ]);
              },
            ),
          ]);
        }
        return InputScreen(
          onSubmit: _submit,
          onJobs: widget.onJobs,
          busy: _busy,
          errorText: _inputError,
          mockScenario: _mock?.scenario,
          onMockScenarioChanged: (s) => setState(() => _mock!.scenario = s),
        );
      case _Phase.progress:
        return ProgressScreen(
          state: _job,
          pollWarning: _pollWarning,
          onCancel: _replay == null ? _cancel : _restart,
          cancelRequested: _cancelRequested,
          cancelError: _cancelError,
          failureReasonCode: result?.reasonCode,
          onRestart: _restart,
        );
      case _Phase.detail:
        return DetailScreen(result: result!, onBack: () => setState(() => _phase = _Phase.result));
      case _Phase.result:
        void detail() => setState(() => _phase = _Phase.detail);
        final kind = resolveScreen(result!, allowVerdictLabels: widget.config.allowVerdictLabels);
        if (kind == ScreenKind.jobFailed) {
          return ProgressScreen(state: _job, failureReasonCode: result.reasonCode, onRestart: _restart);
        }
        return ResultScreen(kind: kind, result: result, onShowDetail: detail, onRestart: _restart);
    }
  }
}
