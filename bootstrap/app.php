<?php

use Illuminate\Foundation\Application;
use Illuminate\Foundation\Configuration\Exceptions;
use Illuminate\Foundation\Configuration\Middleware;
use Illuminate\Http\Request;
use Illuminate\Session\TokenMismatchException;

return Application::configure(basePath: dirname(__DIR__))
    ->withRouting(
        web: __DIR__.'/../routes/web.php',
        commands: __DIR__.'/../routes/console.php',
        channels: __DIR__.'/../routes/channels.php',
        health: '/up',
    )
    ->withMiddleware(function (Middleware $middleware): void {
        $middleware->trustProxies(at: '*');
        $middleware->redirectGuestsTo(fn ($request) => $request->expectsJson() ? null : route('login'));
    })
    ->withExceptions(function (Exceptions $exceptions): void {
        $exceptions->render(function (TokenMismatchException $exception, Request $request) {
            if ($request->isMethod('post') && $request->is('login')) {
                return redirect()->route('login')->with('login_session_expired', true);
            }

            if ($request->is(['team-members', 'team-members/*', 'developers/*', 'add-developers'])) {
                $referer = $request->headers->get('referer');
                $refererHost = $referer ? parse_url($referer, PHP_URL_HOST) : null;
                $destination = $refererHost === $request->getHost() ? $referer : url('/add-developers');

                return redirect($destination)->with('error', 'Your page session expired. Refresh the page and try again.');
            }
        });
    })->create();
