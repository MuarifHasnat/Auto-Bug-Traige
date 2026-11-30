<?php

namespace App\Jobs;

use App\Models\User;
use App\Events\BugUpdated;
use App\Events\AgentProgressUpdated;
use App\Notifications\BugUpdateNotification;
use Illuminate\Bus\Queueable;
use Illuminate\Contracts\Queue\ShouldQueue;
use Illuminate\Foundation\Bus\Dispatchable;
use Illuminate\Queue\InteractsWithQueue;
use Illuminate\Queue\SerializesModels;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\Cache;
use Illuminate\Support\Facades\Crypt;
use Illuminate\Support\Facades\Http;
use Illuminate\Support\Facades\Process;
use Illuminate\Support\Facades\Storage;
use Throwable;

class RunBugTriage implements ShouldQueue
{
    use Dispatchable, InteractsWithQueue, Queueable, SerializesModels;

    public int $timeout = 120;
    public int $tries = 3;

    public function __construct(
        public readonly int $bugId,
        public readonly int $projectId,
        public readonly int $reporterId,
        public readonly array $analysisInput,
    ) {}

    public function handle(): void
    {
        $bug = DB::table('bugs')->where('project_id', $this->projectId)->where('id', $this->bugId)->first();
        if (!$bug || $bug->triage_state === 'complete') return;
        DB::table('bugs')->where('id', $this->bugId)->where('triage_state', 'queued')->update(['triage_state' => 'running', 'updated_at' => now()]);
        $startedAt = microtime(true);
        $doneStatuses = DB::table('project_workflow_statuses')->where('project_id', $this->projectId)->whereRaw('is_done = true')->pluck('name')->all();
        $pastBugs = DB::table('bugs')->where('project_id', $this->projectId)->where('id', '!=', $this->bugId)->whereRaw('is_duplicate = false')
            ->where('triage_state', 'complete')->get(['id', 'title', 'description'])->map(fn ($row) => (array) $row)->all();
        $history = [];
        if ($doneStatuses) {
            foreach (DB::table('bugs')->where('project_id', $this->projectId)->whereIn('status', $doneStatuses)->whereRaw('is_duplicate = false')->whereNotNull('assigned_to')->get(['assigned_to', 'detected_feature', 'triage_result']) as $fixedBug) {
                $entry = $history[$fixedBug->assigned_to] ?? ['resolved_features' => [], 'resolved_languages' => []];
                if ($fixedBug->detected_feature) $entry['resolved_features'][] = strtolower($fixedBug->detected_feature);
                $old = json_decode($fixedBug->triage_result ?: '', true) ?: [];
                $language = strtolower($old['code_help']['language'] ?? '');
                if ($language && $language !== 'unknown') $entry['resolved_languages'][] = $language;
                $history[$fixedBug->assigned_to] = $entry;
            }
        }
        $developers = DB::table('developers')->where('project_id', $this->projectId)->get(['id', 'name', 'skills', 'active_tasks', 'capacity'])
            ->map(fn ($developer) => array_merge((array) $developer, $history[$developer->name] ?? ['resolved_features' => [], 'resolved_languages' => []]))->all();
        $input = [
            ...$this->analysisInput,
            'past_bugs' => $pastBugs,
            'developers' => $developers,
            'groq_api_key' => config('services.groq.key', env('GROQ_API_KEY')),
            'groq_model' => config('services.groq.model', env('GROQ_MODEL', 'qwen/qwen3.8-27b')),
            'groq_vision_model' => config('services.groq.vision_model', env('GROQ_VISION_MODEL', 'qwen/qwen3.8-27b')),
            'github_token' => $this->projectGithubToken(),
        ];
        $runId = trim((string) ($input['run_id'] ?? '')) ?: (string) $this->bugId;
        $progressTrace = [];

        // 1. Try persistent microservice first (FastAPI/HTTP server on port 8001) for millisecond latency
        $analysis = null;
        try {
            $serviceUrl = config('services.ai_microservice.url', 'http://127.0.0.1:8001/api/v1/triage');
            $response = Http::timeout(20)->post($serviceUrl, $input);
            if ($response->successful()) {
                $analysis = $response->json();
            }
        } catch (\Throwable) {
            // Microservice unavailable; fall through gracefully to secure isolated subprocess
            $analysis = null;
        }

        // 2. Subprocess fallback if microservice is offline
        if (!is_array($analysis)) {
            $payloadPath = tempnam(storage_path('app'), 'triage_payload_');
            if ($payloadPath === false) throw new \RuntimeException('Could not prepare triage payload.');
            try {
                file_put_contents($payloadPath, json_encode($input, JSON_THROW_ON_ERROR));
                $python = env('PYTHON_BINARY') ?: (PHP_OS_FAMILY === 'Windows' && is_file('C:\\Python314\\python.exe') ? 'C:\\Python314\\python.exe' : (PHP_OS_FAMILY === 'Windows' ? 'python' : 'python3'));
                $this->publishProgress($runId, 'vision_ocr', 'Vision & OCR', 'started', 'Reading the attached screenshot and report.');
                $stderrBuffer = '';
                $process = Process::timeout(110)->env($this->pythonProcessEnv())->run([$python, base_path('agent/triage.py'), $payloadPath], function (string $type, string $output) use (&$stderrBuffer, $runId, &$progressTrace): void {
                    if ($type !== 'err') return;
                    $stderrBuffer .= $output;
                    while (($newlinePos = strpos($stderrBuffer, "\n")) !== false) {
                        $line = trim(substr($stderrBuffer, 0, $newlinePos));
                        $stderrBuffer = substr($stderrBuffer, $newlinePos + 1);
                        $this->consumeProgressLine($line, $runId, $progressTrace);
                    }
                });
                // Laravel's process fake (and some process drivers) do not invoke
                // the streaming callback. Parse the captured stderr as a fallback.
                if ($progressTrace === []) {
                    foreach (preg_split('/\r?\n/', $process->errorOutput()) ?: [] as $line) {
                        $this->consumeProgressLine(trim($line), $runId, $progressTrace);
                    }
                }
                if (trim($stderrBuffer) !== '') $this->consumeProgressLine(trim($stderrBuffer), $runId, $progressTrace);
            } finally {
                @unlink($payloadPath);
            }
            if (!$process->successful()) throw new \RuntimeException('Triage failed: '.mb_substr($process->errorOutput(), 0, 1000));
            $analysis = json_decode($process->output(), true);
        }

        if (!is_array($analysis)) throw new \RuntimeException('Triage returned an invalid response.');
        $analysis['run_id'] = $runId;
        $analysis['progress_trace'] = $progressTrace;
        $duration = (int) round((microtime(true) - $startedAt) * 1000);
        $isDuplicate = (bool) ($analysis['is_duplicate'] ?? false);
        $assignee = $analysis['assigned_to'] ?? 'Unassigned';
        $status = $isDuplicate ? 'Duplicate' : DB::table('project_workflow_statuses')->where('project_id', $this->projectId)->where('name', '!=', 'Duplicate')->orderBy('position')->value('name');
        $analysis['status'] = $status;

        $assignee = DB::transaction(function () use ($bug, &$analysis, $duration, $isDuplicate, $assignee, $status) {
            $locked = DB::table('bugs')->where('id', $this->bugId)->lockForUpdate()->first();
            if (!$locked || $locked->triage_state === 'complete') return $locked?->assigned_to ?: 'Unassigned';
            $finalAssignee = $assignee;
            if (!$isDuplicate && $finalAssignee !== 'Unassigned') {
                $developer = DB::table('developers')->where('project_id', $this->projectId)->where('name', $finalAssignee)->lockForUpdate()->first();
                $activeStatuses = DB::table('project_workflow_statuses')->where('project_id', $this->projectId)
                    ->whereRaw('is_done = false')->where('name', '!=', 'Duplicate')->pluck('name')->all();
                $activeCount = $activeStatuses ? DB::table('bugs')->where('project_id', $this->projectId)
                    ->where('assigned_to', $finalAssignee)->whereIn('status', $activeStatuses)
                    ->whereRaw('is_duplicate = false')->where('id', '!=', $this->bugId)->count() : 0;
                if (!$developer || $activeCount >= (int) $developer->capacity) {
                    $finalAssignee = 'Unassigned';
                    $analysis['assignment_reason'] = 'The recommended developer reached capacity before assignment; this report was left unassigned for manager review.';
                } else {
                    DB::table('developers')->where('id', $developer->id)->update(['active_tasks' => $activeCount + 1]);
                }
            }
            $analysis['assigned_to'] = $finalAssignee;
            DB::table('bugs')->where('id', $this->bugId)->update([
                'priority' => $analysis['priority'] ?? 'Medium', 'status' => $status, 'assigned_to' => $finalAssignee,
                'recommended_assignee' => $assignee, 'is_duplicate' => DB::raw($isDuplicate ? 'true' : 'false'),
                'duplicate_of' => $analysis['duplicate_of'] ?? null, 'detected_feature' => $analysis['feature'] ?? null,
                'sentiment' => $analysis['sentiment'] ?? 'neutral', 'sentiment_score' => $analysis['sentiment_score'] ?? 0,
                'blocker_signal' => DB::raw(($analysis['blocker_signal'] ?? false) ? 'true' : 'false'),
                'triage_result' => json_encode($analysis, JSON_THROW_ON_ERROR), 'triage_state' => 'complete', 'updated_at' => now(),
            ]);
            DB::table('bug_triage_metrics')->insert([
                'project_id' => $this->projectId, 'bug_id' => $this->bugId, 'triage_duration_ms' => $duration,
                'duplicate_similarity_score' => $analysis['similarity_score'] ?? 0, 'predicted_duplicate' => DB::raw($isDuplicate ? 'true' : 'false'),
                'recommended_assignee' => $assignee, 'created_at' => now(), 'updated_at' => now(),
            ]);
            $this->activity('created', null, 'AI triage complete; status: '.$status.'; priority: '.($analysis['priority'] ?? 'Medium'));
            if ($finalAssignee !== 'Unassigned') {
                $this->activity('assignment_changed', 'Unassigned', $assignee);
            }
            return $finalAssignee;
        });
        $this->broadcastNotice($bug, $assignee);
    }

    public function failed(Throwable $exception): void
    {
        DB::table('bugs')->where('id', $this->bugId)->whereIn('triage_state', ['queued', 'running'])->update([
            'triage_state' => 'failed', 'triage_result' => json_encode(['run_id' => $this->analysisInput['run_id'] ?? null, 'error' => 'Triage failed. Please retry or contact the project manager.']), 'updated_at' => now(),
        ]);
        $this->activity('triage_failed', 'Queued', 'Failed');
    }

    private function consumeProgressLine(string $line, string $runId, array &$progressTrace): void
    {
        if (!str_starts_with($line, '::PROGRESS::')) return;
        $item = json_decode(substr($line, strlen('::PROGRESS::')), true);
        if (!is_array($item)) return;
        $step = trim((string) ($item['step'] ?? ''));
        $status = strtolower(trim((string) ($item['status'] ?? 'started')));
        if ($step === '' || !in_array($status, ['started', 'completed', 'skipped', 'failed'], true)) return;
        $label = mb_substr(trim((string) ($item['label'] ?? $step)), 0, 80);
        $message = mb_substr(trim((string) ($item['message'] ?? '')), 0, 280);
        $message = preg_replace('/\b(?:gsk_[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9]{20,})\b/', '[redacted]', $message) ?? $message;
        $message = preg_replace('/\bBearer\s+\S+/i', 'Bearer [redacted]', $message) ?? $message;
        $timestamp = is_string($item['timestamp'] ?? null) ? $item['timestamp'] : now()->toIso8601String();
        $summary = $this->sanitizeProgressSummary(is_array($item['summary'] ?? null) ? $item['summary'] : []);
        $event = ['step' => $step, 'label' => $label, 'status' => $status, 'message' => $message, 'summary' => $summary, 'timestamp' => $timestamp];
        $progressTrace[] = $event;
        $this->publishProgress($runId, $step, $label, $status, $message, $timestamp, $summary);
    }

    private function publishProgress(string $runId, string $step, string $label, string $status, string $message, ?string $timestamp = null, array $summary = []): void
    {
        $event = ['step' => $step, 'label' => $label, 'status' => $status, 'message' => $message, 'summary' => $summary, 'timestamp' => $timestamp ?: now()->toIso8601String()];
        $cacheKey = "triage_progress:{$this->projectId}:{$runId}";
        $events = Cache::get($cacheKey, []);
        $events[] = $event;
        Cache::put($cacheKey, $events, now()->addMinutes(5));
        try {
            AgentProgressUpdated::dispatch($this->projectId, $runId, $step, $label, $status, $message, $summary, $event['timestamp']);
        } catch (Throwable) {
            // Live updates are optional; triage continues without Reverb.
        }
    }

    private function sanitizeProgressSummary(array $summary): array
    {
        $allowed = ['similarity_score', 'is_duplicate', 'duplicate_of', 'candidate_count', 'language', 'file_count', 'matched_files'];
        return array_intersect_key($summary, array_flip($allowed));
    }

    private function pythonProcessEnv(array $extra = []): array
    {
        $keys = ['APPDATA','LOCALAPPDATA','USERPROFILE','WINDIR','SystemRoot','TEMP','TMP',
                 'PATH','PATHEXT','GROQ_API_KEY','GROQ_MODEL','PYTHON_BINARY'];
        $env = [];
        foreach ($keys as $k) {
            $v = env($k) ?? getenv($k);
            if ($v !== false && $v !== null) $env[$k] = (string) $v;
        }
        return array_merge($env, $extra);
    }

    private function projectGithubToken(): ?string
    {
        $encrypted = DB::table('projects')->where('id', $this->projectId)->value('github_token');
        if (is_string($encrypted) && trim($encrypted) !== '') {
            try {
                return Crypt::decryptString($encrypted);
            } catch (Throwable) {
                // Use the configured server token if this project's token cannot be decrypted.
            }
        }

        $configured = config('services.github.token');
        return is_string($configured) && trim($configured) !== '' ? trim($configured) : null;
    }

    private function activity(string $event, ?string $from, ?string $to): void
    {
        DB::table('bug_activities')->insert([
            'project_id' => $this->projectId, 'bug_id' => $this->bugId, 'actor_id' => $this->reporterId,
            'actor_name' => User::find($this->reporterId)?->name ?? 'Triage agent', 'event_type' => $event,
            'from_value' => $from, 'to_value' => $to, 'created_at' => now(),
        ]);
        event(new BugUpdated($this->projectId, $this->bugId, $event, (string) ($to ?: $event)));
    }

    private function broadcastNotice(object $bug, string $assignee): void
    {
        $userIds = array_filter(array_merge([$this->reporterId], DB::table('bug_watchers')->where('bug_id', $this->bugId)->pluck('user_id')->all()));
        if ($assignee !== 'Unassigned') {
            $userIds = array_merge($userIds, DB::table('project_members')->join('users', 'users.id', '=', 'project_members.user_id')
                ->where('project_members.project_id', $this->projectId)->where('users.name', $assignee)->where('users.role', 'developer')->pluck('users.id')->all());
        }
        $notification = new BugUpdateNotification($this->projectId, $this->bugId, 'triage_complete', 'Bug triage complete', 'AI triage finished and the issue is ready for review.', 'Triage agent');
        User::whereIn('id', array_unique($userIds))->get()->each(fn (User $user) => $user->notify($notification));
    }
}
