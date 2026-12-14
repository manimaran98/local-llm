package com.example.leave;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.anyLong;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.never;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

import com.example.leave.LeaveRequest.Status;
import java.time.Clock;
import java.time.LocalDate;
import java.time.ZoneOffset;
import java.util.List;
import java.util.NoSuchElementException;
import java.util.Optional;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;

/** Reference solution for bench/java_bench.py --check: must kill every service mutant. */
class LeaveServiceTest {

    private static final LocalDate TODAY = LocalDate.of(2026, 3, 2);
    private final LeaveRequestRepository repository = mock(LeaveRequestRepository.class);
    private final Clock clock = Clock.fixed(TODAY.atStartOfDay().toInstant(ZoneOffset.UTC), ZoneOffset.UTC);
    private final LeaveService service = new LeaveService(repository, clock);

    @BeforeEach
    void saveReturnsArgument() {
        when(repository.save(any())).thenAnswer(inv -> inv.getArgument(0));
    }

    private void existing(LeaveRequest... requests) {
        when(repository.findByEmployeeIdAndStatusIn(anyLong(), any())).thenReturn(List.of(requests));
    }

    private static LeaveRequest req(LocalDate start, LocalDate end, Status status) {
        LeaveRequest r = new LeaveRequest(1, start, end);
        r.setStatus(status);
        return r;
    }

    @Test
    void fourteenDaysAllowedFifteenRejected() {
        existing();
        assertEquals(14, service.submit(1, TODAY.plusDays(7), TODAY.plusDays(20)).days());
        assertThrows(LeaveRuleException.class, () -> service.submit(1, TODAY.plusDays(7), TODAY.plusDays(21)));
    }

    @Test
    void endBeforeStartRejected() {
        existing();
        assertThrows(LeaveRuleException.class, () -> service.submit(1, TODAY.plusDays(5), TODAY.plusDays(4)));
    }

    @Test
    void todayAllowedYesterdayRejected() {
        existing();
        service.submit(1, TODAY, TODAY);
        assertThrows(LeaveRuleException.class, () -> service.submit(1, TODAY.minusDays(1), TODAY));
    }

    @Test
    void overlapRejectedEvenOnTheLastDay() {
        existing(req(LocalDate.of(2026, 3, 9), LocalDate.of(2026, 3, 13), Status.APPROVED));
        assertThrows(LeaveRuleException.class,
                () -> service.submit(1, LocalDate.of(2026, 3, 13), LocalDate.of(2026, 3, 16)));
        verify(repository, never()).save(any());
    }

    @Test
    void allowanceIsTwentyDaysPerYear() {
        existing(req(LocalDate.of(2026, 4, 1), LocalDate.of(2026, 4, 10), Status.APPROVED),   // 10 days
                 req(LocalDate.of(2026, 5, 4), LocalDate.of(2026, 5, 9), Status.PENDING));    // 6 days
        assertEquals(4, service.submit(1, LocalDate.of(2026, 6, 1), LocalDate.of(2026, 6, 4)).days());
        assertThrows(LeaveRuleException.class,
                () -> service.submit(1, LocalDate.of(2026, 6, 1), LocalDate.of(2026, 6, 5)));
    }

    @Test
    void lastYearsLeaveDoesNotCount() {
        existing(req(LocalDate.of(2025, 12, 1), LocalDate.of(2025, 12, 14), Status.APPROVED),
                 req(LocalDate.of(2025, 12, 15), LocalDate.of(2025, 12, 20), Status.APPROVED));
        assertEquals(10, service.submit(1, LocalDate.of(2026, 6, 1), LocalDate.of(2026, 6, 10)).days());
    }

    @Test
    void approvePendingOnly() {
        LeaveRequest pending = req(TODAY.plusDays(3), TODAY.plusDays(4), Status.PENDING);
        LeaveRequest approved = req(TODAY.plusDays(5), TODAY.plusDays(6), Status.APPROVED);
        when(repository.findById(1L)).thenReturn(Optional.of(pending));
        when(repository.findById(2L)).thenReturn(Optional.of(approved));
        when(repository.findById(3L)).thenReturn(Optional.empty());
        assertEquals(Status.APPROVED, service.approve(1).getStatus());
        assertThrows(LeaveRuleException.class, () -> service.approve(2));
        assertThrows(NoSuchElementException.class, () -> service.approve(3));
    }
}
