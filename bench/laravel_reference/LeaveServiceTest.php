<?php

namespace Tests\Feature;

use App\Services\LeaveRuleException;
use App\Services\LeaveService;
use Carbon\CarbonImmutable;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Tests\TestCase;

// Reference solution for the service-tests task; used only by `laravel_bench --check`.
class LeaveServiceTest extends TestCase
{
    use RefreshDatabase;

    private LeaveService $service;

    protected function setUp(): void
    {
        parent::setUp();
        $this->travelTo(CarbonImmutable::parse('2026-05-01 09:00:00'));
        $this->service = new LeaveService();
    }

    private function d(string $date): CarbonImmutable
    {
        return CarbonImmutable::parse($date);
    }

    private function assertRule(callable $fn): void
    {
        try {
            $fn();
        } catch (LeaveRuleException) {
            $this->addToAssertionCount(1);

            return;
        }
        $this->fail('expected a LeaveRuleException');
    }

    public function test_fourteen_days_allowed_fifteen_not(): void
    {
        $this->service->submit(1, $this->d('2026-05-04'), $this->d('2026-05-17'));
        $this->assertRule(fn () => $this->service->submit(2, $this->d('2026-05-04'), $this->d('2026-05-18')));
    }

    public function test_allowance_is_twenty_days_per_year(): void
    {
        $this->service->submit(1, $this->d('2026-05-04'), $this->d('2026-05-17'));
        $this->service->submit(1, $this->d('2026-06-01'), $this->d('2026-06-06'));
        $this->assertRule(fn () => $this->service->submit(1, $this->d('2026-06-10'), $this->d('2026-06-10')));
    }

    public function test_allowance_counts_each_year_separately(): void
    {
        $this->service->submit(1, $this->d('2026-05-04'), $this->d('2026-05-17'));
        $this->service->submit(1, $this->d('2026-06-01'), $this->d('2026-06-06'));
        $next = $this->service->submit(1, $this->d('2027-01-04'), $this->d('2027-01-08'));
        $this->assertSame('pending', $next->status);
    }

    public function test_today_allowed_yesterday_not(): void
    {
        $this->service->submit(1, $this->d('2026-05-01'), $this->d('2026-05-01'));
        $this->assertRule(fn () => $this->service->submit(2, $this->d('2026-04-30'), $this->d('2026-04-30')));
    }

    public function test_overlap_refused(): void
    {
        $this->service->submit(1, $this->d('2026-05-04'), $this->d('2026-05-08'));
        $this->assertRule(fn () => $this->service->submit(1, $this->d('2026-05-06'), $this->d('2026-05-10')));
    }

    public function test_only_pending_requests_can_be_approved(): void
    {
        $r = $this->service->submit(1, $this->d('2026-05-04'), $this->d('2026-05-08'));
        $this->assertSame('approved', $this->service->approve($r)->status);
        $this->assertRule(fn () => $this->service->approve($r->fresh()));
    }
}
