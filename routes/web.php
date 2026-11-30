<?php

use App\Http\Controllers\BugAssistantController;
use App\Http\Controllers\BugController;
use App\Http\Controllers\EvaluationController;
use Illuminate\Support\Facades\Route;

Route::get('/', fn () => redirect(auth()->check() ? '/dashboard' : '/login'))->name('home');
Route::get('/signup', [BugController::class, 'signupPage'])->name('signup');
Route::post('/signup', [BugController::class, 'handleSignup']);
Route::get('/login', [BugController::class, 'loginPage'])->name('login');
Route::post('/login', [BugController::class, 'handleLogin']);
Route::middleware('auth')->group(function () {
    Route::get('/pending-access', [BugController::class, 'pendingAccessPage'])->name('pending-access');
    Route::get('/create-project', [BugController::class, 'createProjectPage']);
    Route::post('/create-project', [BugController::class, 'handleCreateProject']);
    Route::post('/project/switch', [BugController::class, 'switchProject'])->name('projects.switch');
    Route::post('/api/project/github-preview', [BugController::class, 'previewGitHubRepo'])->middleware('throttle:5,1')->name('projects.preview-github');
    Route::put('/profile', [BugController::class, 'updateProfile'])->name('profile.update');
    Route::put('/profile/password', [BugController::class, 'updatePassword'])->name('profile.password.update');
    Route::get('/profile', [BugController::class, 'profilePage'])->name('profile.show');
    Route::get('/profile/photo', [BugController::class, 'profilePhoto'])->name('profile.photo');
    Route::get('/u/{id}', [BugController::class, 'sharedProfile'])->whereNumber('id')->name('profile.public');
    Route::post('/presence/ping', [BugController::class, 'presencePing'])->name('presence.ping');
    Route::get('/team-members/{id}/photo', [BugController::class, 'teamMemberPhoto'])->whereNumber('id')->name('team-members.photo');
    Route::post('/api/project/sync-github', [BugController::class, 'syncGitHubRepo'])->middleware('throttle:10,1')->name('projects.sync-github');

    Route::get('/add-developers', [BugController::class, 'addDevelopersPage']);
    Route::get('/team', [BugController::class, 'teamPage'])->name('team.index');
    Route::post('/team-members', [BugController::class, 'addTeamMember']);
    Route::post('/add-developers', [BugController::class, 'storeDeveloper']);
    Route::put('/developers/{id}', [BugController::class, 'updateDeveloper'])->whereNumber('id');
    Route::delete('/developers/{id}', [BugController::class, 'deleteDeveloper'])->whereNumber('id');
    Route::delete('/team-members/{id}', [BugController::class, 'removeTeamMember'])->whereNumber('id')->name('team-members.remove');

    Route::get('/dashboard', [BugController::class, 'dashboardPage']);
    Route::get('/evaluation-lab', [EvaluationController::class, 'index'])->name('evaluation-lab.index');
    Route::get('/workspace', [BugController::class, 'workspacePage']);
    Route::get('/my-reports', [BugController::class, 'myReportedBugsPage'])->name('my-reports.index');
    Route::get('/bugs/{id}', [BugController::class, 'showBug'])->whereNumber('id')->name('bugs.show');
    Route::post('/bugs/{id}/fix-pr', [BugController::class, 'createFixPr'])->whereNumber('id')->name('bugs.fix-pr');
    Route::post('/bugs/{id}/recheck-code', [BugController::class, 'recheckCode'])->whereNumber('id')->name('bugs.recheck-code');
    Route::get('/bugs/{id}/screenshot', [BugController::class, 'showScreenshot'])->whereNumber('id')->name('bugs.screenshot');
    Route::get('/bugs/{id}/report', [BugController::class, 'printableBugReport'])->whereNumber('id')->name('bugs.report');
    Route::get('/ai-agent', [BugController::class, 'aiAgentPage']);
    Route::get('/api/triage-progress/{runId}', [BugController::class, 'triageProgress'])->name('triage.progress');
    Route::get('/api/bugs/{id}/triage-status', [BugController::class, 'triageStatus'])->whereNumber('id')->name('bugs.triage-status');
    Route::get('/notifications', [BugController::class, 'notificationsPage'])->name('notifications.index');
    Route::match(['get', 'post'], '/notifications/{id}/open', [BugController::class, 'openNotification'])->name('notifications.open');
    Route::match(['get', 'post'], '/notifications/{id}/read', [BugController::class, 'markNotificationRead'])->name('notifications.read');
    Route::post('/notifications/read-all', [BugController::class, 'markAllNotificationsRead'])->name('notifications.read-all');
    Route::post('/api/bugs/store', [BugController::class, 'store'])->middleware('throttle:10,1');
    Route::post('/api/bugs/override', [BugController::class, 'override']);
    Route::post('/api/bugs/kanban-move', [BugController::class, 'kanbanMove'])->name('bugs.kanban-move');
    Route::post('/api/bugs/reassign', [BugController::class, 'reassign'])->name('bugs.reassign');
    Route::post('/api/bugs/recommendation/accept', [BugController::class, 'acceptRecommendation'])->name('bugs.recommendation.accept');
    Route::post('/api/bugs/duplicate-review', [BugController::class, 'reviewDuplicatePrediction'])->name('bugs.duplicate-review');
    Route::post('/api/bugs/comments', [BugController::class, 'storeComment'])->name('bugs.comments');
    Route::post('/api/bugs/clarifications', [BugController::class, 'requestClarification'])->name('bugs.clarifications.request');
    Route::post('/api/bugs/clarifications/answer', [BugController::class, 'answerClarification'])->name('bugs.clarifications.answer');
    Route::post('/api/bugs/watch', [BugController::class, 'toggleWatch'])->name('bugs.watch');
    Route::post('/api/bugs/{id}/assistant-chat', [BugAssistantController::class, 'chat'])->whereNumber('id')->middleware('throttle:30,1')->name('bugs.assistant-chat');
    Route::post('/api/bugs/{id}/assistant-follow-up', [BugAssistantController::class, 'followUp'])->whereNumber('id')->middleware('throttle:30,1')->name('bugs.assistant-follow-up');
    Route::post('/api/bugs/{id}/assistant-test-plan', [BugAssistantController::class, 'testPlan'])->whereNumber('id')->middleware('throttle:30,1')->name('bugs.assistant-test-plan');
    Route::post('/api/bug-filters', [BugController::class, 'saveBugFilter'])->name('bug-filters.store');
    Route::delete('/api/bug-filters/{id}', [BugController::class, 'deleteBugFilter'])->whereNumber('id')->name('bug-filters.destroy');
    Route::get('/logout', [BugController::class, 'logout']);
    Route::post('/logout', [BugController::class, 'logout']);
});
