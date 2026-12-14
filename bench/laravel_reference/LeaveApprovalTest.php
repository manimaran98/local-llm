<?php

namespace Tests\Feature;

use App\Models\LeaveRequest;
use App\Models\User;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Tests\TestCase;

// Reference solution for the authz-tests task; used only by `laravel_bench --check`.
class LeaveApprovalTest extends TestCase
{
    use RefreshDatabase;

    private function leaveOf(User $user): LeaveRequest
    {
        return LeaveRequest::create(['employee_id' => $user->id, 'start_date' => '2026-05-04', 'end_date' => '2026-05-08']);
    }

    public function test_guest_gets_401(): void
    {
        $leave = $this->leaveOf(User::factory()->create());
        $this->postJson("/manage/leave/{$leave->id}/approve")->assertUnauthorized();
    }

    public function test_employee_gets_403_and_nothing_changes(): void
    {
        $leave = $this->leaveOf(User::factory()->create());
        $this->actingAs(User::factory()->create())->postJson("/manage/leave/{$leave->id}/approve")->assertForbidden();
        $this->assertSame('pending', $leave->fresh()->status);
    }

    public function test_manager_approves_others_but_not_their_own(): void
    {
        $manager = User::factory()->create(['is_manager' => true]);
        $other = $this->leaveOf(User::factory()->create());
        $own = $this->leaveOf($manager);
        $this->actingAs($manager)->postJson("/manage/leave/{$other->id}/approve")->assertOk()
            ->assertJsonPath('status', 'approved');
        $this->actingAs($manager)->postJson("/manage/leave/{$own->id}/approve")->assertForbidden();
    }
}
