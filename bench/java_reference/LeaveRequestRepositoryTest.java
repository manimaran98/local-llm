package com.example.leave;

import static org.assertj.core.api.Assertions.assertThat;

import com.example.leave.LeaveRequest.Status;
import java.time.LocalDate;
import java.util.List;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.data.jpa.test.autoconfigure.DataJpaTest;

// Reference solution for the repository-tests task; used only by `java_bench --check`.
@DataJpaTest
class LeaveRequestRepositoryTest {

    @Autowired
    private LeaveRequestRepository repository;

    private LeaveRequest save(long employeeId) {
        return repository.save(new LeaveRequest(employeeId, LocalDate.of(2026, 5, 4), LocalDate.of(2026, 5, 8)));
    }

    @Test
    void returnsOnlyThatEmployee() {
        LeaveRequest mine = save(1);
        save(2);
        assertThat(repository.findByEmployeeIdAndStatusIn(1, List.of(Status.PENDING))).containsExactly(mine);
    }

    @Test
    void returnsOnlyTheGivenStatuses() {
        save(1);
        assertThat(repository.findByEmployeeIdAndStatusIn(1, List.of(Status.APPROVED))).isEmpty();
    }
}
