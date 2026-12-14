package com.example.leave;

import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.anyLong;
import static org.mockito.Mockito.when;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.jsonPath;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

import java.time.LocalDate;
import java.util.NoSuchElementException;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.webmvc.test.autoconfigure.WebMvcTest;
import org.springframework.http.MediaType;
import org.springframework.test.context.bean.override.mockito.MockitoBean;
import org.springframework.test.web.servlet.MockMvc;

/** Reference solution for bench/java_bench.py --check: must kill every controller mutant. */
@WebMvcTest(LeaveController.class)
class LeaveControllerTest {

    private static final String VALID = "{\"employeeId\": 7, \"start\": \"2026-03-09\", \"end\": \"2026-03-13\"}";

    @Autowired
    private MockMvc mvc;

    @MockitoBean
    private LeaveService service;

    @Test
    void submitReturns201() throws Exception {
        when(service.submit(anyLong(), any(), any()))
                .thenReturn(new LeaveRequest(7, LocalDate.of(2026, 3, 9), LocalDate.of(2026, 3, 13)));
        mvc.perform(post("/leave").contentType(MediaType.APPLICATION_JSON).content(VALID))
                .andExpect(status().isCreated())
                .andExpect(jsonPath("$.employeeId").value(7));
    }

    @Test
    void missingFieldReturns400() throws Exception {
        mvc.perform(post("/leave").contentType(MediaType.APPLICATION_JSON)
                        .content("{\"start\": \"2026-03-09\", \"end\": \"2026-03-13\"}"))
                .andExpect(status().isBadRequest());
    }

    @Test
    void ruleViolationReturns422WithMessage() throws Exception {
        when(service.submit(anyLong(), any(), any())).thenThrow(new LeaveRuleException("overlaps an existing request"));
        mvc.perform(post("/leave").contentType(MediaType.APPLICATION_JSON).content(VALID))
                .andExpect(status().isUnprocessableContent())
                .andExpect(jsonPath("$.error").value("overlaps an existing request"));
    }

    @Test
    void approveReturns200() throws Exception {
        when(service.approve(5)).thenReturn(new LeaveRequest(7, LocalDate.of(2026, 3, 9), LocalDate.of(2026, 3, 13)));
        mvc.perform(post("/leave/5/approve")).andExpect(status().isOk());
    }

    @Test
    void unknownIdReturns404() throws Exception {
        when(service.approve(9)).thenThrow(new NoSuchElementException());
        mvc.perform(post("/leave/9/approve")).andExpect(status().isNotFound());
    }
}
