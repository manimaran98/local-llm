<?php

namespace Tests\Feature;

use Carbon\CarbonImmutable;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Tests\TestCase;

// Reference solution for the api-tests task; used only by `laravel_bench --check`.
class LeaveApiTest extends TestCase
{
    use RefreshDatabase;

    private array $valid = ['employee_id' => 1, 'start_date' => '2026-05-04', 'end_date' => '2026-05-08'];

    protected function setUp(): void
    {
        parent::setUp();
        $this->travelTo(CarbonImmutable::parse('2026-05-01 09:00:00'));
    }

    public function test_submit_returns_201(): void
    {
        $this->postJson('/leave', $this->valid)->assertStatus(201)->assertJsonPath('status', 'pending');
        $this->assertDatabaseCount('leave_requests', 1);
    }

    public function test_invalid_input_returns_422(): void
    {
        $this->postJson('/leave', ['employee_id' => 1, 'end_date' => '2026-05-08'])
            ->assertStatus(422)->assertJsonValidationErrors('start_date');
    }

    public function test_rule_violation_returns_409_with_the_reason(): void
    {
        $this->postJson('/leave', $this->valid)->assertStatus(201);
        $this->postJson('/leave', $this->valid)->assertStatus(409)
            ->assertJson(['error' => 'overlaps an existing request']);
    }

    public function test_approve_returns_200_then_409(): void
    {
        $id = $this->postJson('/leave', $this->valid)->json('id');
        $this->postJson("/leave/{$id}/approve")->assertOk()->assertJsonPath('status', 'approved');
        $this->postJson("/leave/{$id}/approve")->assertStatus(409);
    }

    public function test_unknown_request_returns_404(): void
    {
        $this->postJson('/leave/999/approve')->assertNotFound();
    }
}
