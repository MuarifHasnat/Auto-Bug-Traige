<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>{{ $profile->name }} · AutoBugTriage</title>
    <script src="{{ file_exists(public_path('js/tailwind.js')) ? '/js/tailwind.js' : 'https://cdn.tailwindcss.com' }}"></script>
    <link rel="stylesheet" href="/css/modern-saas.css">
</head>
<body class="min-h-screen bg-slate-50 text-slate-900 antialiased">
<main class="mx-auto max-w-xl px-5 py-12 sm:py-16">
    <a href="{{ url()->previous() }}" class="mb-4 inline-flex rounded-lg px-2 py-1 text-sm font-semibold text-indigo-700 hover:bg-indigo-50">← Back</a>
    <section class="rounded-2xl border border-slate-200 bg-white p-8 text-center shadow-sm">
        <div class="relative mx-auto flex h-40 w-40 items-center justify-center overflow-hidden rounded-2xl bg-indigo-100 text-4xl font-bold text-indigo-700">
            @if($profile->profile_photo_path)<img src="{{ $profilePhotoUrl }}" class="h-full w-full object-contain" alt="{{ $profile->name }} profile photo">@else{{ strtoupper(substr($profile->name,0,1)) }}@endif
            @if($profile->id === auth()->id() || ($profile->last_seen_at && $profile->last_seen_at->gt(now()->subMinutes(3))))<span class="absolute bottom-2 right-2 h-4 w-4 rounded-full border-2 border-white bg-emerald-500" title="Online" aria-label="Online"></span>@endif
        </div>
        <h1 class="mt-5 text-2xl font-bold">{{ $profile->name }}</h1>
        <p class="mt-1 text-slate-500">{{ ucfirst($profile->role) }}</p>
        @if($profile->role === 'developer')
            <div class="mt-6 text-left">
                <h2 class="text-xs font-bold uppercase tracking-wider text-slate-500">Developer skills</h2>
                <div class="mt-3 flex flex-wrap gap-2">
                    @forelse(array_filter(array_map('trim', explode(',', $profile->skills ?? ''))) as $skill)
                        <span class="rounded-full border border-indigo-100 bg-indigo-50 px-3 py-1.5 text-sm font-semibold text-indigo-700">{{ $skill }}</span>
                    @empty
                        <span class="text-sm text-slate-500">No skills added yet.</span>
                    @endforelse
                </div>
            </div>
        @endif
        <dl class="mt-7 space-y-3 rounded-xl bg-slate-50 p-4 text-left text-sm">
            <div><dt class="text-xs font-semibold uppercase text-slate-500">Email</dt><dd class="mt-0.5 break-all font-medium text-slate-800">{{ $profile->email }}</dd></div>
            @if($profile->phone)<div><dt class="text-xs font-semibold uppercase text-slate-500">Phone</dt><dd class="mt-0.5 font-medium text-slate-800">{{ $profile->phone }}</dd></div>@endif
            <div><dt class="text-xs font-semibold uppercase text-slate-500">Profile ID</dt><dd class="mt-0.5 font-mono">ABT-{{ str_pad((string) $profile->id, 6, '0', STR_PAD_LEFT) }}</dd></div>
        </dl>
    </section>
</main>
</body>
</html>
