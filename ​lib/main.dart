import 'package:flutter/material.dart';

void main() {
  runApp(const RealBetApp());
}

class RealBetApp extends StatelessWidget {
  const RealBetApp({super.key});

  @override
  Widget build(BuildContext context) {
    return MaterialApp(
      title: 'REAL BET',
      debugShowCheckedModeBanner: false,
      home: Scaffold(
        appBar: AppBar(
          title: const Text('Real Bet - Sports & Keno'),
          backgroundColor: Colors.blueGrey,
        ),
        body: const Center(
          child: Text(
            'Welcome to Real Bet!\nApp is running successfully.',
            textAlign: TextAlign.center,
            style: TextStyle(fontSize: 22, fontWeight: FontWeight.bold),
          ),
        ),
      ),
    );
  }
}
