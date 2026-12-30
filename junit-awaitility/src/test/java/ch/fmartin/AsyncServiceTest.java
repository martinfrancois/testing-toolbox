package ch.fmartin;

import org.awaitility.Awaitility;
import org.junit.jupiter.api.Test;

import java.util.List;
import java.util.concurrent.TimeUnit;

import static org.junit.jupiter.api.Assertions.assertTrue;

class AsyncServiceTest {

    @Test
    void addData() {
        // given
        try (AsyncService service = new AsyncService()) {
            List<String> data = service.getData();
            String text = "Hello Awaitility!";

            // when
            service.addData(text);

            // then
            //assertTrue((data).contains(text));

            Awaitility.await()
                    .atMost(5, TimeUnit.SECONDS)  // Maximum time to wait
                    .untilAsserted(() -> {
                        // verify data has been added to the list
                        assertTrue((data).contains(text));
                    });
        }
    }
}