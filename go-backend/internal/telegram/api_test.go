package telegram

import (
	"context"
	"encoding/json"
	"errors"
	"testing"
	"time"

	"waku-go/internal/provider"
)

func TestPollAdvancesOffsetAndSkipsRepeatedUpdates(t *testing.T) {
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	polls := 0
	api := fixtureAPI(t, func(call apiCall) string {
		if call.method != "getUpdates" {
			t.Errorf("unexpected method: %s", call.method)
			return `null`
		}
		polls++
		var offset int64
		if err := json.Unmarshal(call.body["offset"], &offset); err != nil {
			t.Error(err)
		}
		switch polls {
		case 1:
			if offset != 0 {
				t.Errorf("first offset = %d", offset)
			}
			return `[{"update_id":21},{"update_id":22}]`
		case 2:
			if offset != 23 {
				t.Errorf("second offset = %d", offset)
			}
			return `[{"update_id":22,"message":{"message_id":1,"chat":{"id":45,"type":"private"},"from":{"id":46},"text":"/chat duplicate"}}]`
		default:
			if offset != 23 {
				t.Errorf("duplicate changed the offset to %d", offset)
			}
			cancel()
			return `[]`
		}
	})
	r := NewRuntime(api, modelFunc(func(context.Context, string, []provider.Message) (string, error) {
		t.Error("duplicate update reached the model")
		return "", nil
	}), Options{})
	if err := api.Poll(ctx, r); !errors.Is(err, context.Canceled) {
		t.Fatalf("unexpected polling result: %v", err)
	}
	r.Wait()
	if polls != 3 {
		t.Fatalf("expected three polls, got %d", polls)
	}
}
