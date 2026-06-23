import socket
import time
import sys

def run_diagnostics(ip="192.168.6.244", port=5000):
    print("=== Kramer VP-727 Timing Diagnostics ===")
    print(f"Connecting to scaler at {ip}:{port}...")
    
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(3.0)
        s.connect((ip, port))
        
        # Consume greeting
        time.sleep(0.5)
        s.setblocking(False)
        try:
            s.recv(4096)
        except BlockingIOError:
            pass
        s.setblocking(True)
    except Exception as e:
        print(f"\n[CRITICAL ERROR] Failed to connect to the scaler: {e}")
        print("Please verify the scaler is powered on and reachable on the network.")
        sys.exit(1)
        
    def query_reg(reg):
        s.sendall(f"Y 1 {reg}\r".encode('ascii'))
        time.sleep(0.15)
        resp = s.recv(4096).decode('ascii', errors='ignore').strip()
        # Parse Z response: Z <type> <func> <vals...>
        parts = resp.split()
        if len(parts) >= 4 and parts[0] == 'Z' and parts[2] == str(reg):
            return parts[3:]
        return []

    print("Querying active state and registers...")
    
    # Query resolution
    prog_res_resp = query_reg(130)
    prev_res_resp = query_reg(78)
    prog_res = int(prog_res_resp[0]) if prog_res_resp else -1
    prev_res = int(prev_res_resp[0]) if prev_res_resp else -1
    
    # Helper to pull custom timing registers
    def get_custom_timings(base_reg):
        regs = {}
        # HT, HW, HS, HA, HP
        regs["HT"] = int(query_reg(base_reg)[0]) if query_reg(base_reg) else 0
        regs["HW"] = int(query_reg(base_reg+1)[0]) if query_reg(base_reg+1) else 0
        regs["HS"] = int(query_reg(base_reg+2)[0]) if query_reg(base_reg+2) else 0
        regs["HA"] = int(query_reg(base_reg+3)[0]) if query_reg(base_reg+3) else 0
        regs["HP"] = int(query_reg(base_reg+4)[0]) if query_reg(base_reg+4) else 0
        # VT, VW, VS, VA, VP
        regs["VT"] = int(query_reg(base_reg+5)[0]) if query_reg(base_reg+5) else 0
        regs["VW"] = int(query_reg(base_reg+6)[0]) if query_reg(base_reg+6) else 0
        regs["VS"] = int(query_reg(base_reg+7)[0]) if query_reg(base_reg+7) else 0
        regs["VA"] = int(query_reg(base_reg+8)[0]) if query_reg(base_reg+8) else 0
        regs["VP"] = int(query_reg(base_reg+9)[0]) if query_reg(base_reg+9) else 0
        
        # OCLK (integer and fraction parts)
        oclk_resp = query_reg(base_reg+10)
        if oclk_resp:
            regs["oclk_int"] = int(oclk_resp[0])
            regs["oclk_frac"] = int(oclk_resp[1]) if len(oclk_resp) > 1 else 0
        else:
            regs["oclk_int"] = 0
            regs["oclk_frac"] = 0
            
        return regs

    prog_timings = get_custom_timings(133)
    prev_timings = get_custom_timings(81)
    s.close()
    
    def diagnose_bus(name, res_id, t):
        print("\n------------------------------------------")
        print(f"Diagnostics for {name.upper()} Bus:")
        print("------------------------------------------")
        print(f"Active Resolution ID: {res_id} " + ("(User Define)" if res_id == 17 else "(Standard Mode)"))
        
        if res_id != 17:
            print("[INFO] Scaler is outputting standard resolution timings. Custom user mode settings are inactive on this bus.")
            return
            
        # Register Dump
        print("Custom Timing Register Values:")
        print(f"  HTotal (HT): {t['HT']} | HActive (HA): {t['HA']} | HSync (HW): {t['HW']} | HStart (HS): {t['HS']} | HPolarity: {t['HP']}")
        print(f"  VTotal (VT): {t['VT']} | VActive (VA): {t['VA']} | VSync (VW): {t['VW']} | VStart (VS): {t['VS']} | VPolarity: {t['VP']}")
        
        # Pixel Clock Calculation
        oclk = t['oclk_int'] + (t['oclk_frac'] / 1000.0)
        print(f"  Pixel Clock (OCLK): {oclk:.3f} MHz")
        
        warnings = []
        
        # Validation checks
        if t['HT'] <= 0 or t['VT'] <= 0:
            print("[CRITICAL] Horizontal or Vertical Total is 0. Timing generator is invalid!")
            return
            
        h_refresh = (oclk * 1_000_000) / t['HT']
        v_refresh = h_refresh / t['VT']
        
        print("Calculated Signal Frequencies:")
        print(f"  Horizontal Scan Rate: {h_refresh/1000:.2f} kHz")
        print(f"  Vertical Refresh Rate: {v_refresh:.2f} Hz")
        
        # Porch calculations
        h_back_porch = t['HS'] - t['HW']
        h_front_porch = t['HT'] - t['HA'] - t['HS']
        v_back_porch = t['VS']
        v_front_porch = t['VT'] - t['VA'] - t['VW'] - t['VS']
        
        print("Calculated Porch Windows (in pixels/lines):")
        print(f"  Horizontal Sync Back Porch (HBP): {h_back_porch} pixels")
        print(f"  Horizontal Sync Front Porch (HFP): {h_front_porch} pixels")
        print(f"  Vertical Sync Back Porch (VBP): {v_back_porch} lines")
        print(f"  Vertical Sync Front Porch (VFP): {v_front_porch} lines")
        
        # Warning Rules
        if v_refresh < 55.0 or v_refresh > 65.0:
            warnings.append(
                f"[CRITICAL] Vertical refresh rate is {v_refresh:.2f} Hz, which is out of range for standard 60Hz displays. "
                f"Legacy LCDs typically fail to sync or lock below 55Hz (e.g. 44Hz)."
            )
            
        if h_back_porch < 0:
            warnings.append(
                f"[CRITICAL] Horizontal HStart ({t['HS']}) is less than sync width HW ({t['HW']}). "
                f"This creates a negative back porch ({h_back_porch} px), causing active video data to overlap with the horizontal sync pulse. "
                f"Displays will fail to lock and stay blank/blink."
            )
            
        if h_front_porch < 0:
            warnings.append(
                f"[CRITICAL] Horizontal Front Porch is negative ({h_front_porch} px). "
                f"Active width HA ({t['HA']}) and start HS ({t['HS']}) exceed HTotal ({t['HT']}). Visual display overflows blanking intervals."
            )
            
        if v_front_porch < 0:
            warnings.append(
                f"[CRITICAL] Vertical Front Porch is negative ({v_front_porch} lines). "
                f"Vertical Active VA ({t['VA']}), Start VS ({t['VS']}), and Sync VW ({t['VW']}) exceed VTotal ({t['VT']}). "
                f"This usually occurs if the vertical total VT was clamped by a low base resolution limit."
            )
            
        if oclk < 6.0 or oclk > 200.0:
            warnings.append(f"[WARNING] Pixel Clock OCLK ({oclk:.3f} MHz) is outside the scaler's physical synthesizer range (6-200 MHz).")
            
        # Print results
        if not warnings:
            print("[SUCCESS] Timing geometry looks valid and conforms to VESA standards. Monitor should be locking successfully.")
        else:
            print("\nWARNINGS GENERATED:")
            for w in warnings:
                print(w)
                
    diagnose_bus("program", prog_res, prog_timings)
    diagnose_bus("preview", prev_res, prev_timings)

if __name__ == "__main__":
    ip_addr = sys.argv[1] if len(sys.argv) > 1 else "192.168.6.244"
    run_diagnostics(ip=ip_addr)
