<?php

namespace App\Providers;

use Illuminate\Support\Facades\Auth;
use Illuminate\Support\Facades\URL;
use Illuminate\Support\Facades\View;
use Illuminate\Support\ServiceProvider;

class AppServiceProvider extends ServiceProvider
{
    /**
     * Register any application services.
     */
    public function register(): void
    {
        //
    }

    /**
     * Bootstrap any application services.
     */
    public function boot(): void
    {
        if ($this->app->runningInConsole() && class_exists(\Illuminate\Foundation\Console\ServeCommand::class)) {
            \Illuminate\Foundation\Console\ServeCommand::$passthroughVariables = array_values(array_unique(array_merge(
                \Illuminate\Foundation\Console\ServeCommand::$passthroughVariables,
                ['APPDATA', 'LOCALAPPDATA', 'USERPROFILE', 'WINDIR', 'SystemRoot', 'TEMP', 'TMP']
            )));
        }

        if (
            $this->app->environment('production')
            || (isset($_SERVER['HTTP_X_FORWARDED_PROTO']) && $_SERVER['HTTP_X_FORWARDED_PROTO'] === 'https')
            || (isset($_SERVER['HTTPS']) && $_SERVER['HTTPS'] === 'on')
            || str_starts_with(config('app.url', ''), 'https://')
        ) {
            URL::forceScheme('https');
        }

        View::composer('*', function ($view) {
            $request = request();

            if (!$request->attributes->has('unread_notification_count')) {
                $request->attributes->set(
                    'unread_notification_count',
                    Auth::check() ? Auth::user()->unreadNotifications()->count() : 0,
                );
            }

            $view->with('unreadNotificationCount', $request->attributes->get('unread_notification_count'));
        });
    }
}
